#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import os
import textwrap
from typing import IO, TYPE_CHECKING, cast

from lxml import etree
from lxml.builder import ElementMaker

from calibre import guess_type
from calibre.constants import __appname__, numeric_version
from calibre.ebooks.docx.names import KEYWORD_SEPARATORS, DOCXNamespace, property_text
from calibre.ebooks.metadata import authors_to_string, null_remover
from calibre.ebooks.pdf.render.common import PAPER_SIZES
from calibre.utils.date import utcnow
from calibre.utils.localization import canonicalize_lang, lang_as_iso639_1
from calibre.utils.zipfile import ZipFile

if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from optparse import Values

    from calibre.ebooks.conversion.plumber import OptionValues
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.utils.logging import Log


def xml2str(root: etree._Element, pretty_print: bool = False, with_tail: bool = False) -> bytes:
    if hasattr(etree, 'cleanup_namespaces'):
        etree.cleanup_namespaces(root)
    ans = etree.tostring(root, encoding='utf-8', xml_declaration=True, pretty_print=pretty_print, with_tail=with_tail)
    return ans


def page_size(opts: Values | OptionValues) -> tuple[float, float]:
    width, height = PAPER_SIZES[opts.docx_page_size]
    if opts.docx_custom_page_size is not None:
        width, height = map(float, opts.docx_custom_page_size.partition('x')[0::2])
    return width, height


def page_margin(opts: Values | OptionValues, which: str) -> float:
    val = getattr(opts, 'docx_page_margin_' + which)
    if val == 0.0:
        val = getattr(opts, 'margin_' + which)
    return val


def page_effective_area(opts: Values | OptionValues) -> tuple[float, float]:
    width, height = page_size(opts)
    width -= page_margin(opts, 'left') + page_margin(opts, 'right')
    height -= page_margin(opts, 'top') + page_margin(opts, 'bottom')
    return width, height  # in pts


def create_skeleton(opts: Values | OptionValues, namespaces: dict[str, str] | None = None) -> tuple[etree._Element, etree._Element, etree._Element]:
    namespaces = namespaces or DOCXNamespace().namespaces

    def w(x: str) -> str:
        return '{{{}}}{}'.format(namespaces['w'], x)

    dn = {k: v for k, v in namespaces.items() if k in {'w', 'r', 'm', 've', 'o', 'wp', 'w10', 'wne', 'a', 'pic'}}
    E = ElementMaker(namespace=dn['w'], nsmap=dn)
    doc = E.document()
    body = E.body()
    doc.append(body)
    width, height = page_size(opts)
    width, height = int(20 * width), int(20 * height)

    def margin(which: str) -> tuple[str, str]:
        val = page_margin(opts, which)
        return w(which), str(int(val * 20))

    body.append(
        E.sectPr(
            E.pgSz(**{w('w'): str(width), w('h'): str(height)}),
            E.pgMar(**dict(map(margin, 'left top right bottom'.split()))),
            E.cols(**{w('space'): '720'}),
            E.docGrid(**{w('linePitch'): '360'}),
        )
    )

    dn = {k: v for k, v in namespaces.items() if k in tuple('wra') + ('wp',)}
    E = ElementMaker(namespace=dn['w'], nsmap=dn)
    styles = E.styles(
        E.docDefaults(
            E.rPrDefault(
                E.rPr(
                    E.rFonts(**{
                        w('asciiTheme'): 'minorHAnsi',
                        w('eastAsiaTheme'): 'minorEastAsia',
                        w('hAnsiTheme'): 'minorHAnsi',
                        w('cstheme'): 'minorBidi',
                    }),
                    E.sz(**{w('val'): '22'}),
                    E.szCs(**{w('val'): '22'}),
                    E.lang(**{w('val'): 'en-US', w('eastAsia'): 'en-US', w('bidi'): 'ar-SA'}),
                )
            ),
            E.pPrDefault(E.pPr(E.spacing(**{w('after'): '0', w('line'): '276', w('lineRule'): 'auto'}))),
        )
    )
    return doc, styles, body


keyword_separators_table = str.maketrans(dict.fromkeys(KEYWORD_SEPARATORS, '_'))


def update_doc_props(root: etree._Element, mi: Metadata, namespace: DOCXNamespace, apply_null: bool = False, null_fields: Collection[str] = ()) -> None:
    remove_null = null_remover(apply_null, null_fields)

    def tag(name: str, ns: str = 'dc') -> str:
        return f'{{{namespace.namespaces[ns]}}}{name}'

    def removem(name: str, ns: str = 'dc') -> None:
        for child in tuple(root.iterchildren(tag(name, ns))):
            root.remove(child)

    def setm(name: str, text: str | None = None, ns: str = 'dc') -> etree._Element:
        removem(name, ns)
        ans = root.makeelement(tag(name, ns))
        ans.text = text
        root.append(ans)
        return ans

    setm('title', mi.title)
    setm('creator', authors_to_string(mi.authors))
    if mi.tags:
        # The subject is read as a tag, so keep it only if it still is one,
        # and then do not repeat it in the keywords. Note that this changes
        # the order of the tags when reading them back, as the subject is read
        # before the keywords, so ['Alpha', 'Subject'] becomes
        # ['Subject', 'Alpha']. That is harmless, as tags are unordered.
        keywords = list(mi.tags)
        for subject in tuple(root.iterchildren(tag('subject'))):
            if val := property_text(subject).replace(',', '_'):
                if val in keywords:
                    keywords.remove(val)
                else:
                    root.remove(subject)
        if keywords:
            # Replace separators inside tags so that each tag is read back whole
            setm('keywords', ', '.join(t.translate(keyword_separators_table) for t in keywords), ns='cp')
        else:
            removem('keywords', ns='cp')
    elif remove_null('tags'):
        removem('subject')
        removem('keywords', ns='cp')
    if mi.comments:
        setm('description', mi.comments)
    elif remove_null('comments'):
        removem('description')
    # Unrecognized languages and und are null, so as not to write an empty or
    # meaningless language
    if l := (None if mi.is_null('language') else canonicalize_lang(mi.language)):
        setm('language', lang_as_iso639_1(l) or l)
    elif remove_null('languages'):
        removem('language')


class DocumentRelationships:
    def __init__(self, namespace: DOCXNamespace) -> None:
        self.rmap: dict[tuple[str, str, str | None], str] = {}
        self.namespace = namespace
        for typ, target in {
            namespace.names['STYLES']: 'styles.xml',
            namespace.names['NUMBERING']: 'numbering.xml',
            namespace.names['WEB_SETTINGS']: 'webSettings.xml',
            namespace.names['FONTS']: 'fontTable.xml',
        }.items():
            self.add_relationship(target, typ)

    def get_relationship_id(self, target: str, rtype: str, target_mode: str | None = None) -> str | None:
        return self.rmap.get((target, rtype, target_mode))

    def add_relationship(self, target: str, rtype: str, target_mode: str | None = None) -> str:
        ans = self.get_relationship_id(target, rtype, target_mode)
        if ans is None:
            ans = f'rId{len(self.rmap) + 1}'
            self.rmap[(target, rtype, target_mode)] = ans
        return ans

    def add_image(self, target: str) -> str:
        return self.add_relationship(target, self.namespace.names['IMAGES'])

    def serialize(self, only_types: frozenset[str] | None = None) -> bytes:
        namespaces = self.namespace.namespaces
        E = ElementMaker(namespace=namespaces['pr'], nsmap={None: namespaces['pr']})
        relationships = E.Relationships()
        for (target, rtype, target_mode), rid in self.rmap.items():
            if only_types is not None and rtype not in only_types:
                continue
            r = E.Relationship(Id=rid, Type=rtype, Target=target)
            if target_mode is not None:
                r.set('TargetMode', target_mode)
            relationships.append(r)
        return xml2str(relationships)


class DOCX:
    def __init__(self, opts: Values | OptionValues, log: Log) -> None:
        self.namespace = DOCXNamespace()
        namespaces = self.namespace.namespaces
        self.opts, self.log = opts, log
        self.document_relationships = DocumentRelationships(self.namespace)
        self.font_table = etree.Element('{{{}}}fonts'.format(namespaces['w']), nsmap={k: namespaces[k] for k in 'wr'})
        self.numbering = etree.Element('{{{}}}numbering'.format(namespaces['w']), nsmap={k: namespaces[k] for k in 'wr'})
        E = ElementMaker(namespace=namespaces['pr'], nsmap={None: namespaces['pr']})
        self.embedded_fonts = E.Relationships()
        self.fonts: dict[str, bytes] = {}
        self.images: dict[str, Callable[[], bytes | str]] = {}
        # The footnotes or endnotes part, as (name, root), for example: ('footnotes', <w:footnotes>)
        self.notes: tuple[str, etree._Element] | None = None

    # Boilerplate {{{
    @property
    def contenttypes(self) -> bytes:
        E = ElementMaker(namespace=self.namespace.namespaces['ct'], nsmap={None: self.namespace.namespaces['ct']})
        types = E.Types()
        for partname, mt in {
            '/word/footnotes.xml': 'application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml',
            '/word/document.xml': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml',
            '/word/numbering.xml': 'application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml',
            '/word/styles.xml': 'application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml',
            '/word/endnotes.xml': 'application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml',
            '/word/settings.xml': 'application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml',
            '/word/theme/theme1.xml': 'application/vnd.openxmlformats-officedocument.theme+xml',
            '/word/fontTable.xml': 'application/vnd.openxmlformats-officedocument.wordprocessingml.fontTable+xml',
            '/word/webSettings.xml': 'application/vnd.openxmlformats-officedocument.wordprocessingml.webSettings+xml',
            '/docProps/core.xml': 'application/vnd.openxmlformats-package.core-properties+xml',
            '/docProps/app.xml': 'application/vnd.openxmlformats-officedocument.extended-properties+xml',
        }.items():
            types.append(E.Override(PartName=partname, ContentType=mt))
        added = {'png', 'gif', 'jpeg', 'jpg', 'svg', 'xml'}
        for ext in added:
            types.append(E.Default(Extension=ext, ContentType=cast('str', guess_type('a.' + ext)[0])))
        for ext, mt in {
            'rels': 'application/vnd.openxmlformats-package.relationships+xml',
            'odttf': 'application/vnd.openxmlformats-officedocument.obfuscatedFont',
        }.items():
            added.add(ext)
            types.append(E.Default(Extension=ext, ContentType=mt))
        for fname in self.images:
            ext = fname.rpartition(os.extsep)[-1]
            if ext not in added:
                added.add(ext)
                mt = guess_type('a.' + ext)[0]
                if mt:
                    types.append(E.Default(Extension=ext, ContentType=mt))
        return xml2str(types)

    @property
    def appproperties(self) -> bytes:
        E = ElementMaker(namespace=self.namespace.namespaces['ep'], nsmap={None: self.namespace.namespaces['ep']})
        props = E.Properties(
            E.Application(__appname__),
            E.AppVersion(f'{numeric_version[0]:02}.{numeric_version[1]:04}'),
            E.DocSecurity('0'),
            E.HyperlinksChanged('false'),
            E.LinksUpToDate('true'),
            E.ScaleCrop('false'),
            E.SharedDoc('false'),
        )
        if self.mi.publisher:
            props.append(E.Company(self.mi.publisher))
        return xml2str(props)

    @property
    def containerrels(self) -> bytes:
        return textwrap.dedent(
            '''\
        <?xml version='1.0' encoding='utf-8'?>
        <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
            <Relationship Id="rId3" Type="{APPPROPS}" Target="docProps/app.xml"/>
            <Relationship Id="rId2" Type="{DOCPROPS}" Target="docProps/core.xml"/>
            <Relationship Id="rId1" Type="{DOCUMENT}" Target="word/document.xml"/>
        </Relationships>'''.format(**self.namespace.names)
        ).encode('utf-8')

    @property
    def websettings(self) -> bytes:
        E = ElementMaker(namespace=self.namespace.namespaces['w'], nsmap={'w': self.namespace.namespaces['w']})
        ws = E.webSettings(E.optimizeForBrowser, E.allowPNG, E.doNotSaveAsSingleFile)
        return xml2str(ws)

    # }}}

    def convert_metadata(self, mi: Metadata) -> bytes:
        namespaces = self.namespace.namespaces
        E = ElementMaker(namespace=namespaces['cp'], nsmap={x: namespaces[x] for x in 'cp dc dcterms xsi'.split()})
        cp = E.coreProperties(E.revision('1'), E.lastModifiedBy('calibre'))
        ts = utcnow().isoformat('T').rpartition('.')[0] + 'Z'
        for x in 'created modified'.split():
            x = cp.makeelement(
                '{{{}}}{}'.format(namespaces['dcterms'], x),
                attrib={'{{{}}}type'.format(namespaces['xsi']): 'dcterms:W3CDTF'},
            )
            x.text = ts
            cp.append(x)
        self.mi = mi
        update_doc_props(cp, self.mi, self.namespace)
        return xml2str(cp)

    def create_empty_document(self, mi: Metadata) -> None:
        self.document, self.styles = create_skeleton(self.opts)[:2]

    def write(self, path_or_stream: str | IO[bytes], mi: Metadata, create_empty_document: bool = False) -> None:
        if create_empty_document:
            self.create_empty_document(mi)
        with ZipFile(path_or_stream, 'w') as zf:
            zf.writestr('[Content_Types].xml', self.contenttypes)
            zf.writestr('_rels/.rels', self.containerrels)
            zf.writestr('docProps/core.xml', self.convert_metadata(mi))
            zf.writestr('docProps/app.xml', self.appproperties)
            zf.writestr('word/webSettings.xml', self.websettings)
            zf.writestr('word/document.xml', xml2str(self.document))
            zf.writestr('word/styles.xml', xml2str(self.styles))
            zf.writestr('word/numbering.xml', xml2str(self.numbering))
            zf.writestr('word/fontTable.xml', xml2str(self.font_table))
            zf.writestr('word/_rels/document.xml.rels', self.document_relationships.serialize())
            zf.writestr('word/_rels/fontTable.xml.rels', xml2str(self.embedded_fonts))
            if self.notes is not None:
                name, root = self.notes
                zf.writestr(f'word/{name}.xml', xml2str(root))
                # The notes part is in the same folder as the document so it
                # can use the same relationships for hyperlinks and images.
                names = self.namespace.names
                zf.writestr(f'word/_rels/{name}.xml.rels', self.document_relationships.serialize(frozenset((names['LINKS'], names['IMAGES']))))
            for fname, data_getter in self.images.items():
                zf.writestr(fname, data_getter())
            for fname, data in self.fonts.items():
                zf.writestr(fname, data)


if __name__ == '__main__':
    d = DOCX(None, None)  # ty: ignore[invalid-argument-type]  # opts and log are not used by websettings
    print(d.websettings)
