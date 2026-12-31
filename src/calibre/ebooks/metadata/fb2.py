#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Roman Mukhin <ramses_ru at hotmail.com>, 2008, Anatoly Shipitsin <norguhtar at gmail.com>

"""Read meta information from fb2 files"""

import os
import random
import re
from datetime import date
from functools import partial
from string import ascii_letters, digits
from typing import IO, TYPE_CHECKING

from lxml import etree

from calibre import force_unicode, guess_all_extensions, guess_type, prints, strftime
from calibre.ebooks.chardet import xml_to_unicode
from calibre.ebooks.metadata import MetaInformation, check_isbn, null_remover
from calibre.utils.date import parse_only_date
from calibre.utils.img import save_cover_data_to
from calibre.utils.imghdr import identify
from calibre.utils.localization import _, canonicalize_lang, lang_as_iso639_1
from calibre.utils.xml_parse import safe_xml_fromstring
from polyglot.binary import as_base64_unicode

if TYPE_CHECKING:
    import unittest
    from collections.abc import Collection

    from lxml.etree import _Element

    from calibre.ebooks.metadata.book.base import Metadata

NAMESPACES = {
    'fb2': 'http://www.gribuser.ru/xml/fictionbook/2.0',
    'fb21': 'http://www.gribuser.ru/xml/fictionbook/2.1',
    'xlink': 'http://www.w3.org/1999/xlink',
}

tostring = partial(etree.tostring, method='text', encoding='unicode')


def XLINK(tag: str) -> str:
    return '{{{}}}{}'.format(NAMESPACES['xlink'], tag)


# The order of child elements required by the FB2 schema
SCHEMA_ORDER: dict[str, tuple[str, ...]] = {
    'FictionBook': ('stylesheet', 'description', 'body', 'binary'),
    'description': ('title-info', 'src-title-info', 'document-info', 'publish-info', 'custom-info', 'output'),
    'title-info': ('genre', 'author', 'book-title', 'annotation', 'keywords', 'date', 'coverpage', 'lang', 'src-lang', 'translator', 'sequence'),
    'publish-info': ('book-name', 'publisher', 'city', 'year', 'isbn', 'sequence'),
}


class Context:
    def __init__(self, root: _Element) -> None:
        try:
            self.fb_ns = root.nsmap[root.prefix] or NAMESPACES['fb2']
        except Exception:
            self.fb_ns = NAMESPACES['fb2']
        self.namespaces = {'fb': self.fb_ns, 'fb2': self.fb_ns, 'xlink': NAMESPACES['xlink']}

    def XPath(self, *args: str) -> etree.XPath:
        return etree.XPath(*args, namespaces=self.namespaces)

    def get_or_create(self, parent: _Element, tag: str, attribs: dict[str, str] | None = None, at_start: bool = True) -> _Element:
        if attribs is None:
            attribs = {}
        xpathstr = './fb:' + tag
        for n, v in attribs.items():
            xpathstr += f'[@{n}="{v}"]'
        ans = self.XPath(xpathstr)(parent)
        if ans:
            ans = ans[0]
        else:
            ans = self.create_tag(parent, tag, attribs, at_start)
        return ans

    def create_tag(self, parent: _Element, tag: str, attribs: dict[str, str] | None = None, at_start: bool = True) -> _Element:
        if attribs is None:
            attribs = {}
        ans = parent.makeelement(f'{{{self.fb_ns}}}{tag}')
        ans.attrib.update(attribs)
        if at_start:
            parent.insert(0, ans)
        else:
            parent.append(ans)
        return ans

    def create_ordered_tag(self, parent: _Element, tag: str) -> _Element:
        # Insert tag after any existing tags of the same name and before the
        # first tag that must follow it, as required by the FB2 schema
        order = SCHEMA_ORDER.get(etree.QName(parent).localname, ())
        following = order[order.index(tag) + 1 :] if tag in order else ()
        ans = parent.makeelement(f'{{{self.fb_ns}}}{tag}')
        names = {f'{{{self.fb_ns}}}{x}' for x in following}
        for i, child in enumerate(parent):
            if child.tag in names:
                parent.insert(i, ans)
                break
        else:
            parent.append(ans)
        return ans

    def get_or_create_ordered(self, parent: _Element, tag: str) -> _Element:
        existing = self.XPath(f'./fb:{tag}')(parent)
        return existing[0] if existing else self.create_ordered_tag(parent, tag)

    def clear_meta_tags(self, doc: _Element, tag: str) -> None:
        for parent in ('title-info', 'src-title-info', 'publish-info'):
            for x in self.XPath(f'//fb:{parent}/fb:{tag}')(doc):
                x.getparent().remove(x)

    def text2fb2(self, parent: _Element, text: str) -> None:
        lines = text.split('\n')
        for line in lines:
            line = line.strip()
            if line:
                p = self.create_tag(parent, 'p', at_start=False)
                p.text = line
            else:
                self.create_tag(parent, 'empty-line', at_start=False)


def get_fb2_data(stream: IO[bytes]) -> tuple[bytes, str | None]:
    from calibre.utils.zipfile import BadZipfile, ZipFile

    pos = stream.tell()
    try:
        zf = ZipFile(stream)
    except BadZipfile:
        stream.seek(pos)
        ans = stream.read()
        zip_file_name = None
    else:
        names = zf.namelist()
        names = [x for x in names if x.lower().endswith('.fb2')] or names
        zip_file_name = names[0]
        ans = zf.open(zip_file_name).read()
    return ans, zip_file_name


def get_metadata(stream: IO[bytes]) -> Metadata:
    """Return fb2 metadata as a L{MetaInformation} object"""

    root = _get_fbroot(get_fb2_data(stream)[0])
    ctx = Context(root)
    book_title = _parse_book_title(root, ctx)
    authors = _parse_authors(root, ctx) or [_('Unknown')]

    # fallback for book_title
    if book_title:
        book_title = str(book_title)
    else:
        book_title = force_unicode(os.path.splitext(os.path.basename(getattr(stream, 'name', _('Unknown'))))[0])
    mi = MetaInformation(book_title, authors)

    try:
        _parse_cover(root, mi, ctx)
    except Exception:
        pass
    try:
        _parse_comments(root, mi, ctx)
    except Exception:
        pass
    try:
        _parse_tags(root, mi, ctx)
    except Exception:
        pass
    try:
        _parse_series(root, mi, ctx)
    except Exception:
        pass
    try:
        _parse_isbn(root, mi, ctx)
    except Exception:
        pass
    try:
        _parse_publisher(root, mi, ctx)
    except Exception:
        pass
    try:
        _parse_pubdate(root, mi, ctx)
    except Exception:
        pass

    try:
        _parse_language(root, mi, ctx)
    except Exception:
        pass

    return mi


def _parse_authors(root: _Element, ctx: Context) -> list[str]:
    authors = []
    # pick up authors but only from 1 section <title-info>; otherwise it is not consistent!
    # Those are fallbacks: <src-title-info>, <document-info>
    for author_sec in ['title-info', 'src-title-info', 'document-info']:
        for au in ctx.XPath(f'//fb:{author_sec}/fb:author')(root):
            author = _parse_author(au, ctx)
            if author:
                authors.append(author)
        if authors:
            break

    # if no author so far
    if not authors:
        authors.append(_('Unknown'))

    return authors


def _parse_author(elm_author: _Element, ctx: Context) -> str:
    """Returns a list of display author and sortable author"""

    # Read the whole element. A comment can split a name into several text nodes.
    xp_templ = 'normalize-space(fb:%s)'

    author = ctx.XPath(xp_templ % 'first-name')(elm_author)
    lname = ctx.XPath(xp_templ % 'last-name')(elm_author)
    mname = ctx.XPath(xp_templ % 'middle-name')(elm_author)

    if mname:
        author = (author + ' ' + mname).strip()
    if lname:
        author = (author + ' ' + lname).strip()

    # fallback to nickname
    if not author:
        nname = ctx.XPath(xp_templ % 'nickname')(elm_author)
        if nname:
            author = nname

    return str(author)


def _parse_book_title(root: _Element, ctx: Context) -> str:
    # Read the whole element. A comment can split the title into several text nodes.
    for path in ('title-info/fb:book-title', 'src-title-info/fb:book-title', 'publish-info/fb:book-title', 'publish-info/fb:book-name'):
        title = ctx.XPath(f'normalize-space(//fb:{path}[normalize-space()])')(root)
        if title:
            return str(title)
    return ''


def _parse_cover(root: _Element, mi: Metadata, ctx: Context) -> None:
    # pickup from <title-info>, if not exists it fallbacks to <src-title-info>
    imgid = ctx.XPath('substring-after(string(//fb:coverpage/fb:image/@xlink:href), "#")')(root)
    if imgid:
        try:
            _parse_cover_data(root, imgid, mi, ctx)
        except Exception:
            pass


def _parse_cover_data(root: _Element, imgid: str, mi: Metadata, ctx: Context) -> None:
    from calibre.ebooks.fb2 import base64_decode

    elm_binary = ctx.XPath(f'//fb:binary[@id="{imgid}"]')(root)
    if elm_binary:
        mimetype = elm_binary[0].get('content-type', 'image/jpeg')
        mime_extensions = guess_all_extensions(mimetype)

        if not mime_extensions and mimetype.startswith('image/'):
            mimetype_fromid = guess_type(imgid)[0]
            if mimetype_fromid and mimetype_fromid.startswith('image/'):
                mime_extensions = guess_all_extensions(mimetype_fromid)

        if mime_extensions:
            pic_data = elm_binary[0].text
            if pic_data:
                cdata = base64_decode(pic_data.strip())
                fmt = identify(cdata)[0]
                mi.cover_data = (fmt, cdata)
        else:
            prints(f"WARNING: Unsupported coverpage mime-type '{mimetype}' (id=#{imgid})")


def _parse_tags(root: _Element, mi: Metadata, ctx: Context) -> None:
    # pick up genre but only from 1 section <title-info>; otherwise it is not consistent!
    # Those are fallbacks: <src-title-info>
    for genre_sec in ['title-info', 'src-title-info']:
        # -- i18n Translations-- ?
        tags = ctx.XPath(f'//fb:{genre_sec}/fb:genre/text()')(root)
        if tags:
            mi.tags = list(map(str, tags))
            break


def _parse_series(root: _Element, mi: Metadata, ctx: Context) -> None:
    # calibre supports only 1 series: use the 1-st one
    # pick up sequence but only from 1 section in preferred order
    # except <src-title-info>
    xp_ti = '//fb:title-info/fb:sequence[1]'
    xp_pi = '//fb:publish-info/fb:sequence[1]'

    elms_sequence = ctx.XPath(f'{xp_ti}|{xp_pi}')(root)
    if elms_sequence:
        mi.series = elms_sequence[0].get('name', None)
        if mi.series:
            try:
                mi.series_index = float('.'.join(elms_sequence[0].get('number', None).split()[:2]))
            except Exception:
                pass


def _parse_isbn(root: _Element, mi: Metadata, ctx: Context) -> None:
    # some people try to put several isbn in this field, but it is not allowed.  try to stick to the 1-st one in this case
    isbn = ctx.XPath('normalize-space(//fb:publish-info/fb:isbn/text())')(root)
    if isbn:
        # some people try to put several isbn in this field, but it is not allowed.  try to stick to the 1-st one in this case
        if ',' in isbn:
            isbn = isbn[: isbn.index(',')]
        if check_isbn(isbn):
            mi.isbn = isbn


def _annotation_as_text(annotation: _Element, ctx: Context) -> str:
    # Blocks, rows and cells are often not separated by any whitespace
    for x in ctx.XPath('.//fb:p|.//fb:v|.//fb:subtitle|.//fb:text-author|.//fb:date|.//fb:tr|.//fb:empty-line')(annotation):
        if '\n' not in (x.tail or ''):
            x.tail = '\n' + (x.tail or '').lstrip()
    for x in ctx.XPath('.//fb:th|.//fb:td')(annotation):
        if x.getnext() is not None and not (x.tail or '')[:1].isspace():
            x.tail = ' ' + (x.tail or '')
    return tostring(annotation, with_tail=False).strip()


def _parse_comments(root: _Element, mi: Metadata, ctx: Context) -> None:
    # pick up annotation but only from 1 section <title-info>;  fallback: <src-title-info>
    for annotation_sec in ['title-info', 'src-title-info']:
        elms_annotation = ctx.XPath(f'//fb:{annotation_sec}/fb:annotation')(root)
        if elms_annotation:
            mi.comments = _annotation_as_text(elms_annotation[0], ctx)
            # TODO: tags i18n, xslt?
            break


def _parse_publisher(root: _Element, mi: Metadata, ctx: Context) -> None:
    publisher = ctx.XPath('string(//fb:publish-info/fb:publisher/text())')(root)
    if publisher:
        mi.publisher = publisher


def _parse_pubdate(root: _Element, mi: Metadata, ctx: Context) -> None:
    year = ctx.XPath('number(//fb:publish-info/fb:year/text())')(root)
    # Ignore years below 102 as they are either two digit years or would be
    # treated as an undefined date (year 101) by calibre
    if float.is_integer(year) and 102 <= year <= 9999:
        # only year is available, so use 2nd of June
        mi.pubdate = parse_only_date(str(date(int(year), 6, 2)))


def _parse_language(root: _Element, mi: Metadata, ctx: Context) -> None:
    language = ctx.XPath('string(//fb:title-info/fb:lang/text())')(root)
    if language:
        mi.language = language
        mi.languages = [language]


def _get_fbroot(raw: bytes) -> _Element:
    text = xml_to_unicode(raw, strip_encoding_pats=True)[0]
    root = safe_xml_fromstring(text)
    return ensure_namespace(root)


def _set_title(title_info: _Element, mi: Metadata, ctx: Context) -> None:
    if not mi.is_null('title'):
        ctx.clear_meta_tags(title_info, 'book-title')
        title = ctx.get_or_create_ordered(title_info, 'book-title')
        title.text = mi.title


def _set_comments(title_info: _Element, mi: Metadata, ctx: Context, apply_null: bool = False) -> None:
    if mi.is_null('comments'):
        if apply_null:
            ctx.clear_meta_tags(title_info, 'annotation')
    else:
        ctx.clear_meta_tags(title_info, 'annotation')
        title = ctx.get_or_create_ordered(title_info, 'annotation')
        assert mi.comments is not None  # not null, checked above
        text = mi.comments
        # html2text would join the lines of plain text, such as comments read from FB2
        if re.search(r'<[/!]?[a-zA-Z][^<>]*>', text) is not None:
            from calibre.utils.html2text import html2text

            text = html2text(text)
        ctx.text2fb2(title, text.strip())


def _set_authors(title_info: _Element, mi: Metadata, ctx: Context) -> None:
    if not mi.is_null('authors'):
        ctx.clear_meta_tags(title_info, 'author')
        for author in mi.authors:
            author_parts = author.split()
            if not author_parts:
                continue
            atag = ctx.create_ordered_tag(title_info, 'author')
            if len(author_parts) == 1:
                ctx.create_tag(atag, 'nickname').text = author
            else:
                ctx.create_tag(atag, 'first-name').text = author_parts[0]
                author_parts = author_parts[1:]
                if len(author_parts) > 1:
                    ctx.create_tag(atag, 'middle-name', at_start=False).text = author_parts[0]
                    author_parts = author_parts[1:]
                if author_parts:
                    ctx.create_tag(atag, 'last-name', at_start=False).text = ' '.join(author_parts)


def _set_publisher(publish_info: _Element, mi: Metadata, ctx: Context, apply_null: bool = False) -> None:
    if mi.is_null('publisher'):
        if apply_null:
            ctx.clear_meta_tags(publish_info, 'publisher')
        return
    ctx.clear_meta_tags(publish_info, 'publisher')
    tag = ctx.create_ordered_tag(publish_info, 'publisher')
    tag.text = mi.publisher


def _set_pubdate(publish_info: _Element, mi: Metadata, ctx: Context, apply_null: bool = False) -> None:
    if mi.is_null('pubdate'):
        if apply_null:
            ctx.clear_meta_tags(publish_info, 'year')
        return
    ctx.clear_meta_tags(publish_info, 'year')
    tag = ctx.create_ordered_tag(publish_info, 'year')
    tag.text = strftime('%Y', mi.pubdate)


def _set_isbn(publish_info: _Element, mi: Metadata, ctx: Context, apply_null: bool = False) -> None:
    # Invalid ISBNs are treated as null as they would be ignored when reading
    isbn = None if mi.is_null('isbn') else check_isbn(mi.isbn)
    if isbn is None:
        if apply_null:
            ctx.clear_meta_tags(publish_info, 'isbn')
        return
    ctx.clear_meta_tags(publish_info, 'isbn')
    tag = ctx.create_ordered_tag(publish_info, 'isbn')
    tag.text = isbn


def _set_language(title_info: _Element, mi: Metadata, ctx: Context) -> None:
    # lang is a required element so it is only ever updated, never removed.
    # FB2 uses two letter language codes where they exist.
    langs = [x for x in map(canonicalize_lang, mi.languages or ()) if x and x not in ('und', 'mul', 'zxx')]
    if langs:
        tag = ctx.get_or_create_ordered(title_info, 'lang')
        tag.text = lang_as_iso639_1(langs[0]) or langs[0]


def _set_tags(title_info: _Element, mi: Metadata, ctx: Context, apply_null: bool = False) -> None:
    if mi.is_null('tags'):
        if apply_null:
            ctx.clear_meta_tags(title_info, 'genre')
    else:
        ctx.clear_meta_tags(title_info, 'genre')
        for t in mi.tags:
            tag = ctx.create_ordered_tag(title_info, 'genre')
            tag.text = t


def _set_series(title_info: _Element, mi: Metadata, ctx: Context, apply_null: bool = False) -> None:
    if mi.is_null('series'):
        # An explicitly empty series (as from ebook-meta --series "") also
        # clears the series, matching the behavior of the OPF writer
        if apply_null or mi.series is not None:
            ctx.clear_meta_tags(title_info, 'sequence')
    else:
        # Only replace the book's own series, a publisher's series in
        # publish-info is kept as the title-info series takes precedence when
        # reading. It is removed above when clearing, as it would otherwise be
        # read back as the series.
        for x in ctx.XPath('./fb:sequence')(title_info):
            title_info.remove(x)
        seq = ctx.create_ordered_tag(title_info, 'sequence')
        assert mi.series is not None  # not null, checked above
        seq.set('name', mi.series)
        try:
            seq.set('number', f'{mi.series_index:g}')
        except Exception:
            seq.set('number', '1')


def _rnd_name(size: int = 8, chars: str = ascii_letters + digits) -> str:
    return ''.join(random.choice(chars) for x in range(size))


def _rnd_pic_file_name(prefix: str = 'calibre_cover_', size: int = 32, ext: str = 'jpg') -> str:
    return prefix + _rnd_name(size=size) + '.' + ext


def _encode_into_jpeg(data: bytes) -> str:
    data = save_cover_data_to(data)
    return as_base64_unicode(data)


def _set_cover(title_info: _Element, mi: Metadata, ctx: Context) -> None:
    if not mi.is_null('cover_data') and mi.cover_data[1]:
        coverpage = ctx.get_or_create_ordered(title_info, 'coverpage')
        cim_tag = ctx.get_or_create(coverpage, 'image')
        if XLINK('href') in cim_tag.attrib:
            cim_filename = cim_tag.attrib[XLINK('href')][1:]
        else:
            cim_filename = _rnd_pic_file_name('cover')
            cim_tag.attrib[XLINK('href')] = '#' + cim_filename
        fb2_root = cim_tag.getroottree().getroot()
        cim_binary = ctx.get_or_create(fb2_root, 'binary', attribs={'id': cim_filename}, at_start=False)
        cim_binary.attrib['content-type'] = 'image/jpeg'
        cim_binary.text = _encode_into_jpeg(mi.cover_data[1])


def set_metadata(stream: IO[bytes], mi: Metadata, apply_null: bool = False, update_timestamp: bool = False, null_fields: Collection[str] = ()) -> None:
    stream.seek(0)
    remove_null = null_remover(apply_null, null_fields)
    raw, zip_file_name = get_fb2_data(stream)
    root = _get_fbroot(raw)
    ctx = Context(root)
    desc = ctx.get_or_create_ordered(root, 'description')
    ti = ctx.get_or_create_ordered(desc, 'title-info')
    pi = ctx.get_or_create_ordered(desc, 'publish-info')

    indent = ti.text

    _set_comments(ti, mi, ctx, remove_null('comments'))
    _set_series(ti, mi, ctx, remove_null('series'))
    _set_tags(ti, mi, ctx, remove_null('tags'))
    _set_authors(ti, mi, ctx)
    _set_title(ti, mi, ctx)
    _set_language(ti, mi, ctx)
    _set_isbn(pi, mi, ctx, remove_null('isbn'))
    _set_publisher(pi, mi, ctx, remove_null('publisher'))
    _set_pubdate(pi, mi, ctx, remove_null('pubdate'))
    _set_cover(ti, mi, ctx)

    for child in ti:
        child.tail = indent

    # Apparently there exists FB2 reading software that chokes on the use of
    # single quotes in xml declaration. Sigh. See
    # https://www.mobileread.com/forums/showthread.php?p=2273184#post2273184
    raw = b'<?xml version="1.0" encoding="UTF-8"?>\n'
    raw += etree.tostring(root, method='xml', encoding='utf-8', xml_declaration=False)

    if zip_file_name:
        from calibre.utils.zipfile import safe_replace

        safe_replace(stream, zip_file_name, raw)
    else:
        stream.seek(0)
        stream.truncate()
        stream.write(raw)


def ensure_namespace(doc: _Element) -> _Element:
    # Workaround for broken FB2 files produced by convertonlinefree.com. See
    # https://bugs.launchpad.net/bugs/1404701
    bare_tags = False
    for x in ('description', 'body'):
        for z in doc.findall(x):
            ztag = z.tag
            assert isinstance(ztag, str)  # findall() with a tag name yields only elements
            if '{' not in ztag:
                bare_tags = True
                break
    if bare_tags:
        raw = etree.tostring(doc, encoding='unicode')
        raw = re.sub(r'''<(description|body)\s+xmlns=['"]['"]>''', r'<\1>', raw)
        doc = safe_xml_fromstring(raw)
    return doc


def find_tests() -> unittest.TestSuite:
    import unittest
    from io import BytesIO

    raw = b'''<?xml version="1.0" encoding="UTF-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"><description><title-info>
<genre>sf</genre><author><first-name>A</first-name><last-name>B</last-name></author><book-title>T</book-title>
<annotation><p>c</p></annotation><sequence name="S" number="2"/></title-info>
<publish-info><publisher>P</publisher><year>2001</year><sequence name="PS" number="3"/></publish-info>
</description><body><section><p>x</p></section></body></FictionBook>'''

    class Test(unittest.TestCase):
        def roundtrip(self, mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> Metadata:
            stream = BytesIO(raw)
            set_metadata(stream, mi, apply_null=apply_null, null_fields=null_fields)
            stream.seek(0)
            return get_metadata(stream)

        def test_fb2_metadata_preserves_archive_members(self) -> None:
            from calibre.utils.zipfile import ZipFile

            stream = BytesIO()
            with ZipFile(stream, 'w') as zf:
                zf.writestr('notes.txt', b'Keep this')
                zf.writestr('Text/book.FB2', raw)
                zf.writestr('other.fb2', raw)
            set_metadata(stream, MetaInformation('New title', ['A B']))
            stream.seek(0)
            with ZipFile(stream) as zf:
                self.assertEqual(zf.namelist(), ['notes.txt', 'Text/book.FB2', 'other.fb2'])
                self.assertEqual(zf.read('notes.txt'), b'Keep this')
                self.assertEqual(zf.read('other.fb2'), raw)
                self.assertEqual(get_metadata(BytesIO(zf.read('Text/book.FB2'))).title, 'New title')
                self.assertIsNone(zf.testzip())

        def test_fb2_metadata_clear_fields(self) -> None:
            # Only the null fields in null_fields are removed
            o = self.roundtrip(MetaInformation('New', ['A B']), null_fields=('tags', 'publisher'))
            self.assertEqual((o.tags, o.publisher), ([], None))
            self.assertEqual((o.comments, o.series), ('c', 'S'))

        def test_fb2_metadata_clear(self) -> None:
            mi = get_metadata(BytesIO(raw))
            self.assertEqual((mi.series, mi.series_index), ('S', 2))
            # null series without apply_null leaves existing series alone
            mi.series = None
            self.assertEqual(self.roundtrip(mi).series, 'S')
            # explicitly empty series clears it
            mi.series = ''
            self.assertIsNone(self.roundtrip(mi).series)
            # apply_null clears null fields
            mi.series, mi.tags, mi.publisher, mi.comments = None, [], None, None
            o = self.roundtrip(mi, apply_null=True)
            self.assertIsNone(o.series)
            self.assertEqual(o.tags, [])
            self.assertIsNone(o.publisher)
            self.assertIsNone(o.comments)
            self.assertEqual((o.title, o.authors), ('T', ['A B']))

        def test_fb2_complete_title(self) -> None:
            def title(value: bytes, source: bytes = b'', publication: bytes = b'') -> str:
                data = raw.replace(b'<book-title>T', b'<book-title>' + value)
                data = data.replace(b'<publish-info>', source + b'<publish-info>' + publication)
                return get_metadata(BytesIO(data)).title

            alternate = b'<src-title-info><book-title>Original</book-title></src-title-info>'
            edition = b'<book-name>Print edition</book-name>'
            self.assertEqual(title(b'First<!-- note -->  &amp; second', alternate, edition), 'First & second')
            self.assertEqual(title(b'   ', alternate, edition), 'Original')
            self.assertEqual(title(b'', publication=edition), 'Print edition')
            self.assertEqual(title(b'', publication=b'<book-title>Legacy</book-title>'), 'Legacy')

        def test_fb2_complete_author(self) -> None:
            def authors(author: bytes) -> list[str]:
                data = raw.replace(b'<first-name>A</first-name><last-name>B</last-name>', author)
                return get_metadata(BytesIO(data)).authors

            names = b'<first-name>Ab<!--c-->cd</first-name><middle-name>E<!--c-->f</middle-name><last-name>G<!--c-->h</last-name>'
            self.assertEqual(authors(names), ['Abcd Ef Gh'])
            self.assertEqual(authors(b'<nickname>Ni<!--c-->ck</nickname>'), ['Nick'])

        def test_fb2_author_fallback(self) -> None:
            book_author = b'<author><first-name>A</first-name><last-name>B</last-name></author>'
            blank = b'<author><nickname>  </nickname></author>'
            src = raw.replace(
                b'<publish-info>',
                b'<src-title-info><author><nickname>Original</nickname></author><author/></src-title-info>'
                b'<document-info><author><nickname>Editor</nickname></author></document-info><publish-info>',
            )
            # Use all named authors from the first section with any, even if the last entry is empty.
            two = book_author + b'<author><nickname>Second</nickname></author>' + blank
            self.assertEqual(get_metadata(BytesIO(src.replace(book_author, two))).authors, ['A B', 'Second'])
            src = src.replace(book_author, blank)
            self.assertEqual(get_metadata(BytesIO(src)).authors, ['Original'])
            self.assertEqual(get_metadata(BytesIO(src.replace(b'Original', b''))).authors, ['Editor'])

        def test_fb2_comments_paragraphs(self) -> None:
            def comments(annotation: bytes) -> str:
                return get_metadata(BytesIO(raw.replace(b'<p>c</p>', annotation))).comments or ''

            self.assertEqual(comments(b'<p>One <strong>two</strong>.</p> <p>Three.</p><empty-line/><p>Four.</p>'), 'One two.\nThree.\n\nFour.')
            # paragraphs already on separate lines are not separated again
            self.assertEqual(comments(b'<p>One.</p>\n<p>Two.</p>\n'), 'One.\nTwo.')
            self.assertEqual(comments(b'<table><tr><th>A</th><th>B</th></tr><tr><td>C</td> <td>D</td></tr></table>'), 'A B\nC D')
            self.assertEqual(comments(b'<poem><stanza><v>a</v><v>b</v></stanza><date>1900</date></poem><p>c</p>'), 'a\nb\n1900\nc')
            # blank annotations are not comments
            self.assertEqual(comments(b'<p></p><empty-line/>'), '')

        def test_fb2_comments_roundtrip(self) -> None:
            mi = get_metadata(BytesIO(raw))
            for comments, expected in (
                ('<p>One.</p><p>Two.</p>', 'One.\nTwo.'),
                # the lines of plain text, as read from FB2 files, are preserved
                ('One.\nTwo.\n\n1900. A < B & C\n- D', 'One.\nTwo.\n\n1900. A < B & C\n- D'),
            ):
                mi.comments = comments
                for i in range(2):
                    mi = self.roundtrip(mi)
                    self.assertEqual(mi.comments, expected)

        def test_fb2_pubdate_from_year(self) -> None:
            # only the year is stored, the date must not depend on when the file is read
            d = get_metadata(BytesIO(raw)).pubdate
            assert d is not None
            self.assertEqual((d.year, d.month, d.day), (2001, 6, 2))
            for y in (b'99', b'101'):
                self.assertIsNone(get_metadata(BytesIO(raw.replace(b'<year>2001<', b'<year>' + y + b'<'))).pubdate)

        def test_fb2_language_and_isbn(self) -> None:
            def write(data: bytes, mi: Metadata, apply_null: bool = False) -> bytes:
                stream = BytesIO(data)
                set_metadata(stream, mi, apply_null=apply_null)
                return stream.getvalue()

            mi = get_metadata(BytesIO(raw))
            mi.languages, mi.isbn = ['fra'], '9780306406157'
            o = get_metadata(BytesIO(write(raw, mi)))
            self.assertEqual((o.languages, o.isbn), (['fr'], '9780306406157'))
            # an existing lang is updated, not duplicated, and src-title-info is left alone
            src = raw.replace(b'</title-info>', b'<lang>ru</lang></title-info><src-title-info><lang>de</lang></src-title-info>')
            out = write(src, mi)
            self.assertEqual(out.count(b'<lang>'), 2)
            self.assertIn(b'<lang>fr</lang>', out)
            self.assertIn(b'<lang>de</lang>', out)
            # languages without a two letter code are written as three letter codes
            mi.languages = ['haw']
            self.assertIn(b'<lang>haw</lang>', write(src, mi))
            # values that are not languages leave the existing lang alone
            for langs in (['und', 'not a language'], ['mul'], ['zxx']):
                mi.languages = langs
                self.assertIn(b'<lang>ru</lang>', write(src, mi))
            # new tags are placed in the order required by the FB2 schema
            mi.languages, mi.isbn, mi.series = ['fra'], '978-0-306-40615-7', None
            src = raw.replace(b'<publish-info>', b'<publish-info><book-name>N</book-name><city>C</city>')
            out = write(src, mi)
            self.assertIn(b'</annotation>\n<lang>fr</lang>\n<sequence name="S"', out)
            self.assertIn(b'<city>C</city><year>2001</year><isbn>9780306406157</isbn><sequence name="PS"', out)
            # invalid ISBNs are not written and do not replace a valid one
            mi.isbn = '123'
            self.assertIn(b'<isbn>9780306406157</isbn>', write(out, mi))
            self.assertNotIn(b'<isbn>', write(raw, mi))
            # apply_null removes the ISBN but keeps the required lang
            mi.languages, mi.isbn = [], ''
            o = get_metadata(BytesIO(write(out, mi, apply_null=True)))
            self.assertEqual((o.languages, o.isbn), (['fr'], None))

        def test_fb2_schema_order(self) -> None:
            def children(parent: _Element) -> list[str]:
                return [etree.QName(x).localname for x in parent if isinstance(x.tag, str)]

            src = b'''<?xml version="1.0" encoding="UTF-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0"><stylesheet type="text/css"/><description>
<title-info><date>2001</date><translator><nickname>X</nickname></translator></title-info>
<document-info><id>1</id></document-info><custom-info info-type="x">y</custom-info></description>
<body><section><p>x</p></section></body></FictionBook>'''
            mi = MetaInformation('T', ['A B', 'C'])
            mi.tags, mi.comments, mi.languages = ['sf', 'adv'], 'c', ['eng']
            mi.series, mi.series_index, mi.publisher, mi.isbn = 'S', 2, 'P', '9780306406157'
            mi.pubdate = parse_only_date('2001-06-02')
            stream = BytesIO(src)
            set_metadata(stream, mi)
            root = safe_xml_fromstring(stream.getvalue())
            desc = root[1]
            self.assertEqual(children(root), ['stylesheet', 'description', 'body'])
            self.assertEqual(children(desc), ['title-info', 'document-info', 'publish-info', 'custom-info'])
            self.assertEqual(children(desc[0]), ['genre', 'genre', 'author', 'author', 'book-title', 'annotation', 'date', 'lang', 'translator', 'sequence'])
            self.assertEqual(children(desc[2]), ['publisher', 'year', 'isbn'])
            o = get_metadata(BytesIO(stream.getvalue()))
            self.assertEqual((o.tags, o.authors), (['sf', 'adv'], ['A B', 'C']))

            # setting the series keeps the publisher series, clearing it removes it
            src = raw.replace(b'<publish-info>', b'<publish-info><book-name>N</book-name><city>C</city>')
            mi = get_metadata(BytesIO(src))
            mi.series, mi.isbn = 'S2', '9780306406157'
            stream = BytesIO(src)
            set_metadata(stream, mi)
            out = stream.getvalue()
            self.assertIn(b'<sequence name="S2" number="2"/>', out)
            self.assertIn(
                b'<book-name>N</book-name><publisher>P</publisher><city>C</city><year>2001</year><isbn>9780306406157</isbn><sequence name="PS" number="3"/>',
                out,
            )
            mi.series = ''
            stream = BytesIO(out)
            set_metadata(stream, mi)
            self.assertNotIn(b'<sequence', stream.getvalue())
            self.assertIsNone(get_metadata(BytesIO(stream.getvalue())).series)

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
