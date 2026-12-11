#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import os
import re
import shutil
import sys
from typing import IO, TYPE_CHECKING, cast

from lxml import etree

from calibre import guess_type, walk
from calibre.ebooks.docx import InvalidDOCX
from calibre.ebooks.docx.names import KEYWORD_SEPARATORS, DOCXNamespace
from calibre.ebooks.metadata import authors_to_sort_string, string_to_authors
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ptempfile import PersistentTemporaryDirectory
from calibre.utils import StreamOrPath
from calibre.utils.localization import _, canonicalize_lang
from calibre.utils.logging import default_log
from calibre.utils.xml_parse import safe_xml_fromstring
from calibre.utils.zipfile import ZipFile

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from calibre.utils.logging import Log


#: Relationships as returned by DOCX.get_relationships(), a map of id to target and a map of type to target
type Relationships = tuple[dict[str, str], dict[str, str]]


def fromstring(raw: str | bytes, parser: object = None) -> etree._Element:
    return safe_xml_fromstring(raw)


# Read metadata {{{


keyword_separators_pat = re.compile(f'[{re.escape(KEYWORD_SEPARATORS)}]')


def read_doc_props(raw: str | bytes, mi: Metadata, XPath: Callable[[str], etree.XPath]) -> None:
    root = fromstring(raw)
    titles = XPath('//dc:title')(root)
    if titles:
        title = titles[0].text
        if title and title.strip():
            mi.title = title.strip()
    tags = []
    for subject in XPath('//dc:subject')(root):
        # The subject is a single value, not a list, so it is not split
        if subject.text and subject.text.strip():
            tags.append(subject.text.strip().replace(',', '_'))
    for keywords in XPath('//cp:keywords')(root):
        if keywords.text and keywords.text.strip():
            # Keywords can contain spaces, so do not split on whitespace. A
            # single keyword such as "Science fiction" has no separator at all.
            tags.extend(x.strip() for x in keyword_separators_pat.split(keywords.text) if x.strip())
    if tags:
        mi.tags = tags
    authors = XPath('//dc:creator')(root)
    aut = []
    for author in authors:
        if author.text and author.text.strip():
            aut.extend(string_to_authors(author.text))
    if aut:
        mi.authors = aut
        mi.author_sort = authors_to_sort_string(aut)

    desc = XPath('//dc:description')(root)
    if desc:
        raw = etree.tostring(desc[0], method='text', encoding='unicode')
        raw = raw.replace('_x000d_', '')  # Word 2007 mangles newlines in the summary
        mi.comments = raw.strip()

    langs = []
    for lang in XPath('//dc:language')(root):
        if lang.text and lang.text.strip():
            l = canonicalize_lang(lang.text)
            if l:
                langs.append(l)
    if langs:
        mi.languages = langs


def read_app_props(raw: str | bytes, mi: Metadata) -> None:
    root = fromstring(raw)
    company = root.xpath('//*[local-name()="Company"]')
    if company and company[0].text and company[0].text.strip():
        mi.publisher = company[0].text.strip()


def read_default_style_language(raw: str | bytes, mi: Metadata, XPath: Callable[[str], etree.XPath]) -> None:
    root = fromstring(raw)
    for lang in XPath('/w:styles/w:docDefaults/w:rPrDefault/w:rPr/w:lang/@w:val')(root):
        lang = canonicalize_lang(lang)
        if lang:
            mi.languages = [lang]
            break


# }}}


class DOCX:
    def __init__(self, path_or_stream: str | IO[bytes], log: Log | None = None, extract: bool = True) -> None:
        self.docx_is_transitional = True
        self.log = log or default_log
        if extract:
            with StreamOrPath(path_or_stream, 'rb') as stream:
                self.name = getattr(stream, 'name', None) or '<stream>'
                self.extract(stream)
        else:
            # The zip file reads from the stream lazily, so it must remain open
            # hasattr() check above means this is a stream, not a path
            stream = cast('IO[bytes]', path_or_stream) if hasattr(path_or_stream, 'read') else open(path_or_stream, 'rb')  # ruff: ignore[open-file-without-context-manager]
            self.name = getattr(stream, 'name', None) or '<stream>'
            self.init_zipfile(stream)
        self.read_content_types()
        self.read_package_relationships()
        self.namespace = DOCXNamespace(self.docx_is_transitional)

    def init_zipfile(self, stream: IO[bytes]) -> None:
        self.zipf = ZipFile(stream)
        self.names = frozenset(self.zipf.namelist())

    def extract(self, stream: IO[bytes]) -> None:
        self.tdir = PersistentTemporaryDirectory('docx_container')
        try:
            zf = ZipFile(stream)
            zf.extractall(self.tdir)
        except Exception:
            self.log.exception('DOCX appears to be invalid ZIP file, trying a more forgiving ZIP parser')
            from calibre.utils.localunzip import extractall

            stream.seek(0)
            extractall(stream, self.tdir)

        self.names = {}
        for f in walk(self.tdir):
            name = os.path.relpath(f, self.tdir).replace(os.sep, '/')
            self.names[name] = f

    def exists(self, name: str) -> bool:
        return name in self.names

    def read(self, name: str) -> bytes:
        if hasattr(self, 'zipf'):
            return self.zipf.open(name).read()
        path = self.names[name]
        with open(path, 'rb') as f:
            return f.read()

    def read_content_types(self) -> None:
        try:
            raw = self.read('[Content_Types].xml')
        except KeyError:
            raise InvalidDOCX(f'The file {self.name} docx file has no [Content_Types].xml')
        root = fromstring(raw)
        self.content_types = {}
        self.default_content_types = {}
        for item in root.xpath('//*[local-name()="Types"]/*[local-name()="Default" and @Extension and @ContentType]'):
            self.default_content_types[item.get('Extension').lower()] = item.get('ContentType')
        for item in root.xpath('//*[local-name()="Types"]/*[local-name()="Override" and @PartName and @ContentType]'):
            name = item.get('PartName').lstrip('/')
            self.content_types[name] = item.get('ContentType')

    def content_type(self, name: str) -> str | None:
        if name in self.content_types:
            return self.content_types[name]
        ext = name.rpartition('.')[-1].lower()
        if ext in self.default_content_types:
            return self.default_content_types[ext]
        return guess_type(name)[0]

    def read_package_relationships(self) -> None:
        try:
            raw = self.read('_rels/.rels')
        except KeyError:
            raise InvalidDOCX(f'The file {self.name} docx file has no _rels/.rels')
        root = fromstring(raw)
        self.relationships = {}
        self.relationships_rmap = {}
        for item in root.xpath('//*[local-name()="Relationships"]/*[local-name()="Relationship" and @Type and @Target]'):
            target = item.get('Target').lstrip('/')
            typ = item.get('Type')
            if target == 'word/document.xml':
                self.docx_is_transitional = typ != 'http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument'
            self.relationships[typ] = target
            self.relationships_rmap[target] = typ

    @property
    def document_name(self) -> str:
        name = self.relationships.get(self.namespace.names['DOCUMENT'], None)
        if name is None:
            names = tuple(n for n in self.names if n == 'document.xml' or n.endswith('/document.xml'))
            if not names:
                raise InvalidDOCX(f'The file {self.name} docx file has no main document')
            name = names[0]
        return name

    @property
    def document(self) -> etree._Element:
        return fromstring(self.read(self.document_name))

    @property
    def document_relationships(self) -> Relationships:
        return self.get_relationships(self.document_name)

    def get_relationships(self, name: str) -> Relationships:
        base = '/'.join(name.split('/')[:-1])
        by_id: dict[str, str] = {}
        by_type: dict[str, str] = {}
        parts = name.split('/')
        name = '/'.join(parts[:-1] + ['_rels', parts[-1] + '.rels'])
        try:
            raw = self.read(name)
        except KeyError:
            pass
        else:
            root = fromstring(raw)
            for item in root.xpath('//*[local-name()="Relationships"]/*[local-name()="Relationship" and @Type and @Target]'):
                target = item.get('Target')
                if item.get('TargetMode', None) != 'External' and not target.startswith('#'):
                    target = '/'.join((base, target.lstrip('/')))
                typ = item.get('Type')
                Id = item.get('Id')
                by_id[Id] = by_type[typ] = target

        return by_id, by_type

    def get_document_properties_names(self) -> Iterator[str | None]:
        for rtype, default in (('DOCPROPS', 'docprops/core.xml'), ('APPPROPS', 'docprops/app.xml')):
            name = self.relationships.get(self.namespace.names[rtype], None)
            if name is not None and not self.exists(name):
                # OPC part names are case-insensitive, so the relationship
                # target may differ in case from the name in the ZIP file
                q = name.lower()
                name = next((n for n in self.names if n.lower() == q), name)
            if name is None:
                name = next((n for n in self.names if n.lower() == default), None)
            yield name

    @property
    def metadata(self) -> Metadata:
        mi = Metadata(_('Unknown'))
        dp_name, ap_name = self.get_document_properties_names()
        if dp_name:
            try:
                raw = self.read(dp_name)
            except KeyError:
                pass
            else:
                read_doc_props(raw, mi, self.namespace.XPath)
        if mi.is_null('language'):
            try:
                raw = self.read('word/styles.xml')
            except KeyError:
                pass
            else:
                read_default_style_language(raw, mi, self.namespace.XPath)

        ap_name = self.relationships.get(self.namespace.names['APPPROPS'], None)
        if ap_name:
            try:
                raw = self.read(ap_name)
            except KeyError:
                pass
            else:
                read_app_props(raw, mi)

        return mi

    def close(self) -> None:
        if hasattr(self, 'zipf'):
            self.zipf.close()
        else:
            try:
                shutil.rmtree(self.tdir)
            except OSError:
                pass


if __name__ == '__main__':
    d = DOCX(sys.argv[-1], extract=False)
    print(d.metadata)
