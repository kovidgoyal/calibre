#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

import json
import re
import sys
from collections import defaultdict
from datetime import datetime
from itertools import repeat
from typing import TYPE_CHECKING, cast

from lxml import etree
from lxml.builder import ElementMaker

from calibre import prints
from calibre.ebooks.metadata import check_doi, check_isbn, string_to_authors
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.opf2 import dump_dict
from calibre.utils.cleantext import clean_xml_chars
from calibre.utils.date import is_date_undefined, isoformat, now, parse_date
from calibre.utils.localization import _, canonicalize_lang, lang_as_iso639_1
from calibre.utils.xml_parse import safe_xml_fromstring

if TYPE_CHECKING:
    import unittest
    from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping, Sequence

    from lxml.etree import _Element

    from calibre.ebooks.metadata.book.base import FieldMetadataDict

_xml_declaration = re.compile(r'<\?xml[^<>]+encoding\s*=\s*[\'"](.*?)[\'"][^<>]*>', re.IGNORECASE)

NS_MAP = {
    'rdf': 'http://www.w3.org/1999/02/22-rdf-syntax-ns#',
    'dc': 'http://purl.org/dc/elements/1.1/',
    'pdf': 'http://ns.adobe.com/pdf/1.3/',
    'pdfx': 'http://ns.adobe.com/pdfx/1.3/',
    'xmp': 'http://ns.adobe.com/xap/1.0/',
    'xmpidq': 'http://ns.adobe.com/xmp/Identifier/qual/1.0/',
    'xmpMM': 'http://ns.adobe.com/xap/1.0/mm/',
    'xmpRights': 'http://ns.adobe.com/xap/1.0/rights/',
    'xmpBJ': 'http://ns.adobe.com/xap/1.0/bj/',
    'xmpTPg': 'http://ns.adobe.com/xap/1.0/t/pg/',
    'xmpDM': 'http://ns.adobe.com/xmp/1.0/DynamicMedia/',
    'prism': 'http://prismstandard.org/namespaces/basic/2.0/',
    'crossmark': 'http://crossref.org/crossmark/1.0/',
    'xml': 'http://www.w3.org/XML/1998/namespace',
    'x': 'adobe:ns:meta/',
    'calibre': 'http://calibre-ebook.com/xmp-namespace',
    'calibreSI': 'http://calibre-ebook.com/xmp-namespace-series-index',
    'calibreCC': 'http://calibre-ebook.com/xmp-namespace-custom-columns',
}
KNOWN_ID_SCHEMES = {'isbn', 'url', 'doi'}


def expand(name: str) -> str:
    prefix, name = name.partition(':')[::2]
    return f'{{{NS_MAP[prefix]}}}{name}'


xpath_cache: dict[str, etree.XPath] = {}


def XPath(expr: str) -> etree.XPath:
    ans = xpath_cache.get(expr)
    if ans is None:
        xpath_cache[expr] = ans = etree.XPath(expr, namespaces=NS_MAP)
    return ans


def parse_xmp_packet(raw_bytes: bytes) -> _Element:
    raw_bytes = raw_bytes.strip()
    enc = None
    pat = r'''<?xpacket\s+[^>]*?begin\s*=\s*['"]([^'"]*)['"]'''
    encodings = ('8', '16-le', '16-be', '32-le', '32-be')
    header = raw_bytes[:1024]
    emap = {'\ufeff'.encode('utf-' + x): 'utf-' + x for x in encodings}
    emap[b''] = 'utf-8'
    for q in encodings:
        m = re.search(pat.encode('utf-' + q), header)
        if m is not None:
            enc = emap.get(m.group(1), enc)
            break
    if enc is None:
        return safe_xml_fromstring(raw_bytes)
    raw = _xml_declaration.sub('', raw_bytes.decode(enc))  # lxml barfs if encoding declaration present in unicode string
    return safe_xml_fromstring(raw)


def serialize_xmp_packet(root: _Element, encoding: str = 'utf-8') -> bytes:
    root.tail = '\n' + '\n'.join(repeat(' ' * 100, 30))  # Adobe spec recommends inserting padding at the end of the packet
    raw_bytes = etree.tostring(root, encoding=encoding, pretty_print=True, with_tail=True, method='xml')
    return b'<?xpacket begin="%s" id="W5M0MpCehiHzreSzNTczkc9d"?>\n%s\n<?xpacket end="w"?>' % (
        '\ufeff'.encode(encoding),
        raw_bytes,
    )


def read_simple_property(elem: _Element | None) -> str | None:
    # A simple property
    if elem is not None:
        if elem.text:
            return elem.text
        return elem.get(expand('rdf:resource'), '')


def read_lang_alt(parent: _Element) -> _Element | None:
    # A text value with possible alternate values in different languages
    items = XPath('descendant::rdf:li[@xml:lang="x-default"]')(parent)
    if items:
        return items[0]
    items = XPath('descendant::rdf:li')(parent)
    if items:
        return items[0]


def read_sequence(parent: _Element) -> Iterator[str | None]:
    # A sequence or set of values (assumes simple properties in the sequence)
    for item in XPath('descendant::rdf:li')(parent):
        yield read_simple_property(item)


def uniq[T](vals: Sequence[T] | None, kmap: Callable[[T], Hashable] = lambda x: x) -> tuple[T, ...]:
    """Remove all duplicates from vals, while preserving order. kmap must be a
    callable that returns a hashable value for every item in vals"""
    vals = vals or ()
    lvals = (kmap(x) for x in vals)
    seen = set()
    seen_add = seen.add
    return tuple(x for x, k in zip(vals, lvals) if k not in seen and not seen_add(k))  # ty: ignore[redundant-condition]


def multiple_sequences(expr: str, root: _Element) -> list[str]:
    # Get all values for sequence elements matching expr, ensuring the returned
    # list contains distinct non-null elements preserving their order.
    ans = []
    for item in XPath(expr)(root):
        ans += list(read_sequence(item))
    return list(filter(None, uniq(ans)))


def first_alt(expr: str, root: _Element) -> str | None:
    # The first element matching expr, assumes that the element contains a
    # language alternate array
    for item in XPath(expr)(root):
        q = read_simple_property(read_lang_alt(item))
        if q:
            return q


def first_simple(expr: str, root: _Element) -> str | None:
    # The value for the first occurrence of an element matching expr (assumes
    # simple property)
    for item in XPath(expr)(root):
        q = read_simple_property(item)
        if q:
            return q


def first_sequence(expr: str, root: _Element) -> str | None:
    # The first item in a sequence
    for item in XPath(expr)(root):
        for ans in read_sequence(item):
            return ans


def read_series(root: _Element) -> tuple[str, float] | tuple[None, None]:
    for item in XPath('//calibre:series')(root):
        val = XPath('descendant::rdf:value')(item)
        if val:
            series = val[0].text
            if series and series.strip():
                series_index = 1.0
                for si in XPath('descendant::calibreSI:series_index')(item):
                    try:
                        series_index = float(si.text)
                    except TypeError, ValueError:
                        continue
                    else:
                        break
                return series, series_index
    return None, None


def read_user_metadata(mi: Metadata, root: _Element) -> None:
    from calibre.ebooks.metadata.book.json_codec import decode_is_multiple, disable_composite_evaluation
    from calibre.utils.config import from_json

    fields = set()
    for item in XPath('//calibre:custom_metadata')(root):
        for li in XPath('./rdf:Bag/rdf:li')(item):
            name = XPath('descendant::calibreCC:name')(li)
            if name:
                name = name[0].text
                if name.startswith('#') and name not in fields:
                    val = XPath('descendant::rdf:value')(li)
                    if val:
                        fm = val[0].text
                        try:
                            fm = json.loads(fm, object_hook=from_json)
                            decode_is_multiple(fm)
                            disable_composite_evaluation(fm)
                            mi.set_user_metadata(name, fm)
                            fields.add(name)
                        except Exception:
                            prints('Failed to read user metadata:', name)
                            import traceback

                            traceback.print_exc()


def read_xmp_identifers(parent: _Element) -> Iterator[tuple[str | None, str]]:
    '''For example:
    <rdf:li rdf:parseType="Resource"><xmpidq:Scheme>URL</xmp:idq><rdf:value>http://foo.com</rdf:value></rdf:li>
    or the longer form:
    <rdf:li><rdf:Description><xmpidq:Scheme>URL</xmp:idq><rdf:value>http://foo.com</rdf:value></rdf:Description></rdf:li>
    '''
    for li in XPath('./rdf:Bag/rdf:li')(parent):
        is_resource = li.attrib.get(expand('rdf:parseType'), None) == 'Resource'
        is_resource = is_resource or (len(li) == 1 and li[0].tag == expand('rdf:Description'))
        if not is_resource:
            yield None, li.text or ''
        value = XPath('descendant::rdf:value')(li)
        if not value:
            continue
        value = value[0].text or ''
        scheme = XPath('descendant::xmpidq:Scheme')(li)
        if not scheme:
            yield None, value
        else:
            yield scheme[0].text or '', value


def safe_parse_date(raw: str | None) -> datetime | None:
    if raw:
        try:
            return parse_date(raw)
        except Exception:
            pass


def more_recent(one: datetime | None, two: datetime | None) -> datetime | None:
    if one is None:
        return two
    if two is None:
        return one
    try:
        return max(one, two)
    except Exception:
        return one


def is_escaped_pdf_string(text: str) -> bool:
    # Some PDF producers, such as Nitro PDF, write the escaped bytes of UTF-16
    # PDF strings into XMP instead of their text. See
    # https://bugs.launchpad.net/calibre/+bug/1541981
    return text.lstrip().startswith(r'\376\377')


def metadata_from_xmp_packet(raw_bytes: bytes) -> Metadata:
    root = parse_xmp_packet(raw_bytes)
    mi = Metadata(_('Unknown'))
    title = first_alt('//dc:title', root)
    if title:
        if is_escaped_pdf_string(title):
            raise ValueError('Corrupted XMP metadata packet detected, probably generated by Nitro PDF')
        mi.title = title
    authors = multiple_sequences('//dc:creator', root)
    if authors:
        mi.authors = [au for aus in authors for au in string_to_authors(aus)]
    tags = multiple_sequences('//dc:subject', root) or multiple_sequences('//pdf:Keywords', root)
    if tags:
        mi.tags = tags
    comments = first_alt('//dc:description', root)
    if comments:
        mi.comments = comments
    publishers = multiple_sequences('//dc:publisher', root)
    if publishers:
        mi.publisher = publishers[0]
    # parse_date() returns the undefined date when there is no date, which
    # would then be written back as a real date
    if raw_pubdate := first_sequence('//dc:date', root) or first_simple('//xmp:CreateDate', root):
        try:
            pubdate = parse_date(raw_pubdate, assume_utc=False)
        except Exception:
            pass
        else:
            if not is_date_undefined(pubdate):
                mi.pubdate = pubdate
    bkp = first_simple('//xmp:CreatorTool', root)
    if bkp and not is_escaped_pdf_string(bkp):
        mi.book_producer = bkp
    md = safe_parse_date(first_simple('//xmp:MetadataDate', root))
    mod = safe_parse_date(first_simple('//xmp:ModifyDate', root))
    fd = more_recent(md, mod)
    if fd is not None:
        mi.metadata_date = fd
    rating = first_simple('//calibre:rating', root)
    if rating is not None:
        try:
            rating = float(rating)
            if 0 <= rating <= 10:
                mi.rating = rating
        except ValueError, TypeError:
            pass
    series, series_index = read_series(root)
    if series:
        mi.series, mi.series_index = series, series_index
    for x in ('title_sort', 'author_sort'):
        for elem in XPath('//calibre:' + x)(root):
            val = read_simple_property(elem)
            if val:
                setattr(mi, x, val)
                break
    for x in ('link_maps', 'user_categories'):
        val = first_simple('//calibre:' + x, root)
        if val:
            try:
                setattr(mi, x, json.loads(val))
            except Exception:
                pass
        elif x == 'link_maps':
            val = first_simple('//calibre:author_link_map', root)
            if val:
                try:
                    setattr(mi, x, {'authors': json.loads(val)})
                except Exception:
                    pass

    languages = multiple_sequences('//dc:language', root)
    if languages:
        languages = list(filter(None, map(canonicalize_lang, languages)))
        if languages:
            mi.languages = languages

    identifiers = {}
    for xmpid in XPath('//xmp:Identifier')(root):
        for scheme, value in read_xmp_identifers(xmpid):
            if scheme and value:
                identifiers[scheme.lower()] = value

    for namespace in ('prism', 'pdfx'):
        for scheme in KNOWN_ID_SCHEMES:
            if scheme not in identifiers:
                val = first_simple(f'//{namespace}:{scheme}', root)
                scheme = scheme.lower()
                if scheme == 'isbn':
                    val = check_isbn(val)
                elif scheme == 'doi':
                    val = check_doi(val)
                if val:
                    identifiers[scheme] = val

    # Check Dublin Core for recognizable identifier types
    for scheme, check_func in {'doi': check_doi, 'isbn': check_isbn}.items():
        if scheme not in identifiers:
            val = check_func(first_simple('//dc:identifier', root))
            if val:
                identifiers[scheme] = val

    if identifiers:
        mi.set_identifiers(identifiers)

    read_user_metadata(mi, root)

    return mi


def consolidate_metadata(info_mi: Metadata, info: Mapping[str, str | bytes]) -> Metadata:
    """When both the PDF Info dict and XMP metadata are present, prefer the xmp
    metadata unless the Info ModDate is never than the XMP MetadataDate. This
    is the algorithm recommended by the PDF spec."""
    try:
        raw = cast('bytes', info['xmp_metadata']).rstrip()  # pdfinfo stores the XMP packet as bytes
        if not raw:
            return info_mi
        xmp_mi = metadata_from_xmp_packet(raw)
    except Exception:
        import traceback

        traceback.print_exc()
        return info_mi
    info_title, info_authors, info_tags = (
        info_mi.title or _('Unknown'),
        list(info_mi.authors or ()),
        list(info_mi.tags or ()),
    )
    info_mi.smart_update(xmp_mi, replace_metadata=True)
    prefer_info = False
    if 'ModDate' in info and hasattr(xmp_mi, 'metadata_date'):
        try:
            info_date = parse_date(info['ModDate'])
        except Exception:
            pass
        else:
            metadata_date = xmp_mi.metadata_date
            assert isinstance(metadata_date, datetime)  # set by metadata_from_xmp_packet()
            prefer_info = info_date > metadata_date
    if prefer_info:
        info_mi.title, info_mi.authors, info_mi.tags = info_title, info_authors, info_tags
    else:
        # We'll use the xmp tags/authors but fallback to the info ones if the
        # xmp does not have tags/authors. smart_update() should have taken care of
        # the rest
        info_mi.authors, info_mi.tags = (
            (info_authors if xmp_mi.is_null('authors') else xmp_mi.authors),
            xmp_mi.tags or info_tags,
        )
    return info_mi


def nsmap(*args: str) -> dict[str, str]:
    return {x: NS_MAP[x] for x in args}


def create_simple_property(parent: _Element, tag: str, value: str) -> None:
    e = parent.makeelement(expand(tag))
    parent.append(e)
    e.text = value


def create_alt_property(parent: _Element, tag: str, value: str) -> None:
    e = parent.makeelement(expand(tag))
    parent.append(e)
    alt = e.makeelement(expand('rdf:Alt'))
    e.append(alt)
    li = alt.makeelement(expand('rdf:li'))
    alt.append(li)
    li.set(expand('xml:lang'), 'x-default')
    li.text = value


def create_sequence_property(parent: _Element, tag: str, val: Iterable[str | bytes], ordered: bool = True) -> None:
    e = parent.makeelement(expand(tag))
    parent.append(e)
    seq = e.makeelement(expand('rdf:' + ('Seq' if ordered else 'Bag')))
    e.append(seq)
    for x in val:
        li = seq.makeelement(expand('rdf:li'))
        li.text = x
        seq.append(li)


def create_identifiers(xmp: _Element, identifiers: Mapping[str, str]) -> None:
    xmpid = xmp.makeelement(expand('xmp:Identifier'))
    xmp.append(xmpid)
    bag = xmpid.makeelement(expand('rdf:Bag'))
    xmpid.append(bag)
    for scheme, value in identifiers.items():
        li = bag.makeelement(expand('rdf:li'))
        li.set(expand('rdf:parseType'), 'Resource')
        bag.append(li)
        s = li.makeelement(expand('xmpidq:Scheme'))
        s.text = scheme
        li.append(s)
        val = li.makeelement(expand('rdf:value'))
        li.append(val)
        val.text = value


def create_series(calibre: _Element, series: str, series_index: float | None) -> None:
    s = calibre.makeelement(expand('calibre:series'))
    s.set(expand('rdf:parseType'), 'Resource')
    calibre.append(s)
    val = s.makeelement(expand('rdf:value'))
    s.append(val)
    val.text = series
    try:
        series_index = 1.0 if series_index is None else float(series_index)
    except TypeError, ValueError:
        series_index = 1.0
    si = s.makeelement(expand('calibreSI:series_index'))
    si.text = f'{series_index:.2f}'
    s.append(si)


def create_user_metadata(calibre: _Element, all_user_metadata: Mapping[str, FieldMetadataDict]) -> None:
    from calibre.ebooks.metadata.book.json_codec import encode_is_multiple, object_to_unicode
    from calibre.utils.config import to_json

    s = calibre.makeelement(expand('calibre:custom_metadata'))
    calibre.append(s)
    bag = s.makeelement(expand('rdf:Bag'))
    s.append(bag)
    for name, ufm in all_user_metadata.items():
        try:
            # shallow copy, the serialized form is not a FieldMetadataDict, see encode_is_multiple()
            sfm: dict[str, object] = dict(ufm)
            encode_is_multiple(sfm)
            fm = json.dumps(object_to_unicode(sfm), default=to_json, ensure_ascii=False)
        except Exception:
            prints('Failed to write user metadata:', name)
            import traceback

            traceback.print_exc()
            continue
        li = bag.makeelement(expand('rdf:li'))
        li.set(expand('rdf:parseType'), 'Resource')
        bag.append(li)
        n = li.makeelement(expand('calibreCC:name'))
        li.append(n)
        n.text = name
        val = li.makeelement(expand('rdf:value'))
        val.text = fm
        li.append(val)


def metadata_to_xmp_packet(mi: Metadata) -> bytes:
    A = ElementMaker(namespace=NS_MAP['x'], nsmap=nsmap('x'))
    R = ElementMaker(namespace=NS_MAP['rdf'], nsmap=nsmap('rdf'))
    root = A.xmpmeta(R.RDF)
    rdf = root[0]
    dc = rdf.makeelement(expand('rdf:Description'), nsmap=nsmap('dc'))
    dc.set(expand('rdf:about'), '')
    rdf.append(dc)
    for prop, tag in {'title': 'dc:title', 'comments': 'dc:description'}.items():
        val = mi.get(prop) or ''
        assert isinstance(val, str)  # title and comments are strings
        create_alt_property(dc, tag, val)
    for prop, (tag, ordered) in {
        'authors': ('dc:creator', True),
        'tags': ('dc:subject', False),
        'publisher': ('dc:publisher', False),
    }.items():
        val = mi.get(prop) or ()
        if isinstance(val, (str, bytes)):
            val = [val]
        assert isinstance(val, (list, tuple))  # authors and tags are lists
        create_sequence_property(dc, tag, val, ordered)
    # The undefined date is how calibre stores a missing published date
    if not mi.is_null('pubdate') and not is_date_undefined(mi.pubdate):
        assert mi.pubdate is not None
        create_sequence_property(dc, 'dc:date', [isoformat(mi.pubdate, as_utc=False)])  # Adobe spec recommends local time
    if not mi.is_null('languages'):
        langs = list(filter(None, (lang_as_iso639_1(x) or canonicalize_lang(x) for x in mi.languages)))
        if langs:
            create_sequence_property(dc, 'dc:language', langs, ordered=False)

    xmp = rdf.makeelement(expand('rdf:Description'), nsmap=nsmap('xmp', 'xmpidq'))
    xmp.set(expand('rdf:about'), '')
    rdf.append(xmp)
    if mi.book_producer:
        creator = xmp.makeelement(expand('xmp:CreatorTool'))
        try:
            creator.text = mi.book_producer
        except ValueError:
            creator.text = clean_xml_chars(mi.book_producer)
        if creator.text and creator.text.strip() and not is_escaped_pdf_string(creator.text):
            xmp.append(creator)
    extra_ids = {}
    for x in ('prism', 'pdfx'):
        p = extra_ids[x] = rdf.makeelement(expand('rdf:Description'), nsmap=nsmap(x))
        p.set(expand('rdf:about'), '')
        rdf.append(p)

    identifiers = mi.get_identifiers()
    if identifiers:
        create_identifiers(xmp, identifiers)
        for scheme, val in identifiers.items():
            if scheme in {'isbn', 'doi'}:
                for prefix, parent in extra_ids.items():
                    ie = parent.makeelement(expand(f'{prefix}:{scheme}'))
                    ie.text = val
                    parent.append(ie)

    d = xmp.makeelement(expand('xmp:MetadataDate'))
    d.text = isoformat(now(), as_utc=False)
    xmp.append(d)

    calibre = rdf.makeelement(expand('rdf:Description'), nsmap=nsmap('calibre', 'calibreSI', 'calibreCC'))
    calibre.set(expand('rdf:about'), '')
    rdf.append(calibre)
    if not mi.is_null('rating'):
        assert mi.rating is not None
        try:
            r = float(mi.rating)
        except TypeError, ValueError:
            pass
        else:
            create_simple_property(calibre, 'calibre:rating', f'{r:g}')
    if not mi.is_null('series'):
        assert mi.series is not None
        create_series(calibre, mi.series, mi.series_index)
    if not mi.is_null('timestamp'):
        assert mi.timestamp is not None
        create_simple_property(calibre, 'calibre:timestamp', isoformat(mi.timestamp, as_utc=False))
    for x in ('link_maps', 'user_categories'):
        val = getattr(mi, x, None)
        if val:
            create_simple_property(calibre, 'calibre:' + x, dump_dict(val))

    for x in ('title_sort', 'author_sort'):
        if not mi.is_null(x):
            create_simple_property(calibre, 'calibre:' + x, getattr(mi, x))

    all_user_metadata = mi.get_all_user_metadata(True)
    if all_user_metadata:
        create_user_metadata(calibre, all_user_metadata)
    return serialize_xmp_packet(root)


def find_used_namespaces(elem: _Element) -> set[str | None]:
    def getns(x: str) -> str | None:
        return x.partition('}')[0][1:] if '}' in x else None

    tag = elem.tag
    assert isinstance(tag, str)  # only called on elements selected by XPath('.../*') and iterchildren(etree.Element)
    ans = {getns(x) for x in list(elem.attrib) + [tag]}
    for child in elem.iterchildren(etree.Element):
        ans |= find_used_namespaces(child)
    return ans


def find_preferred_prefix(namespace: str, elems: Iterable[_Element]) -> str | None:
    for elem in elems:
        ans = {v: k for k, v in elem.nsmap.items()}.get(namespace)
        if ans is not None:
            return ans
        return find_preferred_prefix(namespace, elem.iterchildren(etree.Element))


def find_nsmap(elems: Sequence[_Element]) -> dict[str, str]:
    used_namespaces = set()
    for elem in elems:
        used_namespaces |= find_used_namespaces(elem)
    ans = {}
    used_namespaces -= {NS_MAP['xml'], NS_MAP['x'], None, NS_MAP['rdf']}
    rmap = {v: k for k, v in NS_MAP.items()}
    i = 0
    for ns in used_namespaces:
        if ns in rmap:
            ans[rmap[ns]] = ns
        else:
            pp = find_preferred_prefix(ns, elems)
            if pp and pp not in ans:
                ans[pp] = ns
            else:
                i += 1
                ans[f'ns{i}'] = ns
    return ans


def clone_into(parent: _Element, elem: _Element) -> None:
    "Clone the element, assuming that all namespace declarations are present in parent"
    clone = parent.makeelement(elem.tag)
    parent.append(clone)
    if elem.text and not elem.text.isspace():
        clone.text = elem.text
    if elem.tail and not elem.tail.isspace():
        clone.tail = elem.tail
    clone.attrib.update(elem.attrib)
    for child in elem.iterchildren(etree.Element):
        clone_into(clone, child)


def merge_xmp_packet(old: bytes, new: bytes, *, clear_creator: bool = False) -> bytes:
    """Merge metadata present in the old packet that is not present in the new
    one into the new one. Assumes the new packet was generated by
    metadata_to_xmp_packet()"""
    old_root, new_root = parse_xmp_packet(old), parse_xmp_packet(new)
    # As per the adobe spec all metadata items have to be present inside top-level rdf:Description containers
    item_xpath = XPath('//rdf:RDF/rdf:Description/*')

    # First remove all data fields that metadata_to_xmp_packet() knows about,
    # since either they will have been set or if not present, imply they have
    # been cleared
    defined_tags = {expand(prefix + ':' + scheme) for prefix in ('prism', 'pdfx') for scheme in KNOWN_ID_SCHEMES}
    defined_tags |= {expand('dc:' + x) for x in ('identifier', 'title', 'creator', 'date', 'description', 'language', 'publisher', 'subject')}
    defined_tags |= {expand('xmp:' + x) for x in ('MetadataDate', 'Identifier')}
    if clear_creator:
        defined_tags.add(expand('xmp:CreatorTool'))
    elif old_creator := first_simple('//xmp:CreatorTool', old_root):
        # Keep the original property, including any qualifiers, for an unchanged tool.
        for creator in XPath('//xmp:CreatorTool')(new_root):
            if creator.text == old_creator:
                creator.getparent().remove(creator)
    # For redundancy also remove all fields explicitly set in the new packet
    defined_tags |= {x.tag for x in item_xpath(new_root)}
    calibrens = '{{{}}}'.format(NS_MAP['calibre'])
    for elem in item_xpath(old_root):
        drop = (
            elem.tag in defined_tags
            or (elem.tag and elem.tag.startswith(calibrens))
            # Values corrupted by the producer would otherwise survive in a packet whose title is no longer corrupted
            or is_escaped_pdf_string(''.join(elem.itertext()))
        )
        if drop:
            elem.getparent().remove(elem)

    # Group all items into groups based on their namespaces
    groups = defaultdict(list)
    for item in item_xpath(new_root):
        ns = item.nsmap[item.prefix]
        groups[ns].append(item)

    for item in item_xpath(old_root):
        ns = item.nsmap[item.prefix]
        groups[ns].append(item)

    A = ElementMaker(namespace=NS_MAP['x'], nsmap=nsmap('x'))
    R = ElementMaker(namespace=NS_MAP['rdf'], nsmap=nsmap('rdf'))
    root = A.xmpmeta(R.RDF)
    rdf = root[0]

    for namespace in sorted(groups, key=lambda x: {NS_MAP['dc']: 'a', NS_MAP['xmp']: 'b', NS_MAP['calibre']: 'c'}.get(x, 'z' + x)):
        items = groups[namespace]
        desc = rdf.makeelement(expand('rdf:Description'), nsmap=find_nsmap(items))
        desc.set(expand('rdf:about'), '')
        rdf.append(desc)
        for item in items:
            clone_into(desc, item)

    return serialize_xmp_packet(root)


def find_tests() -> unittest.TestSuite:
    import unittest

    def packet(creator_tool: str, title: str = r'\376\377\000O\000l\000d') -> bytes:
        return f'''<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/">
<xmp:CreateDate>2010-11-11T21:31:17+02:00</xmp:CreateDate><xmp:CreatorTool>{creator_tool}</xmp:CreatorTool>
</rdf:Description>
<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title><rdf:Alt><rdf:li xml:lang="x-default">{title}</rdf:li></rdf:Alt></dc:title>
</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>'''.encode()

    class TestXMP(unittest.TestCase):
        def test_xmp_book_producer(self) -> None:
            mi = Metadata('Title', ['Author'])
            old = packet('Previous tool', 'Title')
            empty = metadata_to_xmp_packet(mi)
            self.assertEqual(metadata_from_xmp_packet(merge_xmp_packet(old, empty)).book_producer, 'Previous tool')
            self.assertIsNone(metadata_from_xmp_packet(merge_xmp_packet(old, empty, clear_creator=True)).book_producer)
            mi.book_producer = 'Editor & Typesetter'
            new = metadata_to_xmp_packet(mi)
            for raw in (new, merge_xmp_packet(old, new)):
                self.assertEqual(metadata_from_xmp_packet(raw).book_producer, mi.book_producer)
            mi.book_producer = 'Editor'
            for tool in (' Editor ', 'Ed\x7fitor'):
                merged = merge_xmp_packet(packet(tool, 'Title'), metadata_to_xmp_packet(mi))
                self.assertEqual(metadata_from_xmp_packet(merged).book_producer, 'Editor')

        def test_preserve_xmp_creator_details(self) -> None:
            mi = Metadata('New title', ['Author'])
            for tool in ('Editor', ' Editor ', 'Ed\x7fitor'):
                old = packet(tool, 'Old title').replace(b'<xmp:CreatorTool>', b'<xmp:CreatorTool xml:lang="en">')
                mi.book_producer = tool
                merged = merge_xmp_packet(old, metadata_to_xmp_packet(mi))
                self.assertEqual(XPath('//xmp:CreatorTool/@xml:lang')(parse_xmp_packet(merged)), ['en'])
                self.assertEqual(metadata_from_xmp_packet(merged).book_producer, tool)
            mi.book_producer = 'Some\x01Tool'
            self.assertEqual(metadata_from_xmp_packet(metadata_to_xmp_packet(mi)).book_producer, 'SomeTool')
            mi.book_producer = r'\376\377\000A\000p\000p'
            self.assertIsNone(metadata_from_xmp_packet(metadata_to_xmp_packet(mi)).book_producer)

        def test_merge_drops_escaped_pdf_strings(self) -> None:
            new = metadata_to_xmp_packet(Metadata('New title', ['Some Author']))
            for creator_tool, expected in ((r'\376\377\000A\000p\000p', None), ('Some App', 'Some App')):
                with self.subTest(creator_tool=creator_tool):
                    self.assertRaises(ValueError, metadata_from_xmp_packet, packet(creator_tool))
                    merged = merge_xmp_packet(packet(creator_tool), new)
                    mi = metadata_from_xmp_packet(merged)
                    self.assertEqual(mi.title, 'New title')
                    self.assertEqual(mi.book_producer, expected)
                    self.assertIn(b'2010-11-11T21:31:17+02:00', merged)
                    self.assertNotIn(rb'\376\377', merged)

        def test_read_ignores_escaped_creator_tool(self) -> None:
            mi = metadata_from_xmp_packet(packet(r'\376\377\000A\000p\000p', title='Clean title'))
            self.assertEqual(mi.title, 'Clean title')
            self.assertIsNone(mi.book_producer)

        def test_undefined_pubdate(self) -> None:
            from calibre.utils.date import UNDEFINED_DATE

            # No date is read as no published date, not the undefined date
            raw = packet('App', title='Old').replace(b'<xmp:CreateDate>2010-11-11T21:31:17+02:00</xmp:CreateDate>', b'')
            self.assertIsNone(metadata_from_xmp_packet(raw).pubdate)
            # The undefined date is not written, and is removed from the old packet
            mi = Metadata('T', ['A'])
            mi.pubdate = UNDEFINED_DATE
            new = metadata_to_xmp_packet(mi)
            self.assertNotIn(b'dc:date', new)
            self.assertIsNone(metadata_from_xmp_packet(merge_xmp_packet(raw, new)).pubdate)
            # nor read from packets that older versions of calibre wrote it to
            raw = raw.replace(b'</dc:title>', b'</dc:title><dc:date><rdf:Seq><rdf:li>0101-01-01T00:00:00+00:00</rdf:li></rdf:Seq></dc:date>')
            self.assertIsNone(metadata_from_xmp_packet(raw).pubdate)
            # Real dates are kept
            mi.pubdate = parse_date('2001-06-02', assume_utc=True)
            pubdate = metadata_from_xmp_packet(metadata_to_xmp_packet(mi)).pubdate
            self.assertEqual(pubdate.year if pubdate else None, 2001)

        def test_read_after_toc_import(self) -> None:
            # toc.py registers XPath extension functions globally, its prefix
            # must not hide the calibre namespace used here
            from calibre.ebooks.oeb.polish.toc import TOC

            TOC()  # ensure the lazy import actually happens
            mi = Metadata('T', ['A'])
            mi.series, mi.series_index = 'S', 7
            ans = metadata_from_xmp_packet(metadata_to_xmp_packet(mi))
            self.assertEqual((ans.series, ans.series_index), ('S', 7))

        def test_doi(self) -> None:
            prism_ns = NS_MAP['prism']
            # Registrant codes can have more than four digits and subdivisions
            for doi in ('10.1000/182', '10.48550/arXiv.2301.00001', '10.21105/joss.01234', '10.1000.10/123456'):
                with self.subTest(doi=doi):
                    self.assertEqual(check_doi(f'doi:{doi}'), doi)
                    self.assertEqual(check_doi(f'https://doi.org/{doi}'), doi)
                    raw = packet('App', title='T').replace(b'</dc:title>', f'</dc:title><dc:identifier>doi:{doi}</dc:identifier>'.encode())
                    self.assertEqual(metadata_from_xmp_packet(raw).get_identifiers().get('doi'), doi)
                    prism = f'<rdf:Description rdf:about="" xmlns:prism="{prism_ns}"><prism:doi>{doi}</prism:doi></rdf:Description>'
                    raw = packet('App', title='T').replace(b'</rdf:RDF>', prism.encode() + b'</rdf:RDF>')
                    self.assertEqual(metadata_from_xmp_packet(raw).get_identifiers().get('doi'), doi)
            for val in ('10.123/x', '10.1234', 'ISBN 9780306406157', 'v210.12345/6', 'build 3.10.20230/1', '(10.1234/).'):
                with self.subTest(val=val):
                    self.assertIsNone(check_doi(val))
            sici = '10.1002/(SICI)1097-4636(199709)36:4<433::AID-JBM1>3.0.CO;2-#'
            for val, expected in (
                ('JOSS, 10.21105/joss.01234, 2022', '10.21105/joss.01234'),
                ('(doi:10.21105/joss.01234).', '10.21105/joss.01234'),
                ('<https://doi.org/10.1000/182>;', '10.1000/182'),
                ('"10.1000/a(b)"', '10.1000/a(b)'),
                (f'[{sici}]', sici),
                ('doi.10.1000/182', '10.1000/182'),
            ):
                with self.subTest(val=val):
                    self.assertEqual(check_doi(val), expected)

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestXMP)


if __name__ == '__main__':
    from calibre.utils.podofo import get_xmp_metadata

    xmp_packet = get_xmp_metadata(sys.argv[-1])
    if xmp_packet is None:
        raise SystemExit('No XMP metadata found')
    mi = metadata_from_xmp_packet(xmp_packet)
    np = metadata_to_xmp_packet(mi)
    print(merge_xmp_packet(xmp_packet, np))
