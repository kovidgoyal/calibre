#!/usr/bin/env python
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import json
import re
from collections import defaultdict
from contextlib import suppress
from functools import wraps
from operator import attrgetter
from typing import TYPE_CHECKING, Literal, NamedTuple, cast, overload

from lxml import etree

from calibre import prints
from calibre.ebooks.metadata import authors_to_string, check_isbn, fmt_sidx, null_remover, string_to_authors
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.book.json_codec import decode_is_multiple, disable_composite_evaluation, encode_is_multiple, object_to_unicode
from calibre.ebooks.metadata.utils import create_manifest_item, ensure_unique, normalize_languages, parse_opf, pretty_print_opf
from calibre.ebooks.oeb.base import DC, OPF, OPF2_NSMAP
from calibre.utils.config import from_json, to_json
from calibre.utils.date import fix_only_date, is_date_undefined, isoformat, utcnow, w3cdtf
from calibre.utils.date import parse_date as parse_date_
from calibre.utils.icu import lower as icu_lower
from calibre.utils.iso8601 import parse_iso8601
from calibre.utils.localization import _, canonicalize_lang

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
    from datetime import datetime

    from _typeshed import SupportsRead
    from lxml.etree import _Element

    from calibre.ebooks.metadata.utils import OPFVersion

type Prefixes = dict[str, str]
type Refines = defaultdict[str | None, list[_Element]]
type SchemedProperties = defaultdict[str, list[tuple[str | None, str | None, str]]]
type Refdef = tuple[str, str, str | None]
type MetadataDict = dict[str, object]
type DictReader = Callable[[_Element, Prefixes, Refines], MetadataDict | None]
type DictWriter = Callable[[_Element, Prefixes, Refines, Mapping[str, object] | None], None]

# Utils {{{
_xpath_cache: dict[str, etree.XPath] = {}
_re_cache: dict[tuple[str, int], re.Pattern[str]] = {}


def uniq[T](vals: Iterable[T] | None) -> list[T]:
    """Remove all duplicates from vals, while preserving order."""
    vals = vals or ()
    seen = set()
    seen_add = seen.add
    return [x for x in vals if x not in seen and not seen_add(x)]  # ty: ignore[redundant-condition]


def dump_dict(cats: Mapping[str, object] | None) -> str:
    return json.dumps(object_to_unicode(cats or {}), ensure_ascii=False, skipkeys=True)


def XPath(x: str) -> etree.XPath:
    try:
        return _xpath_cache[x]
    except KeyError:
        _xpath_cache[x] = ans = etree.XPath(x, namespaces=OPF2_NSMAP)
        return ans


def regex(r: str, flags: int = 0) -> re.Pattern[str]:
    try:
        return _re_cache[(r, flags)]
    except KeyError:
        _re_cache[(r, flags)] = ans = re.compile(r, flags)
        return ans


def remove_refines(e: _Element, refines: Refines) -> None:
    for x in refines[e.get('id')]:
        x.getparent().remove(x)  # ty: ignore[missing-union-attribute] refines are only read from/added to the metadata element
    refines.pop(e.get('id'), None)


def remove_element(e: _Element, refines: Refines) -> None:
    remove_refines(e, refines)
    e.getparent().remove(e)  # ty: ignore[missing-union-attribute] callers only pass elements that are in the OPF tree


def metadata_text(elem: _Element) -> str:
    # XML comments and processing instructions can split a value across text nodes.
    return (''.join(elem.itertext()) if len(elem) else elem.text or '').strip()


def set_metadata_text(elem: _Element, val: str | None) -> None:
    # Replace the entire old value, keeping attributes, comments and processing instructions
    for child in elem:
        if isinstance(child.tag, str):
            elem.remove(child)
        else:
            child.tail = None
    elem.text = val


def properties_for_id(item_id: str | None, refines: Refines) -> dict[str, str]:
    ans: dict[str, str] = {}
    if item_id:
        for elem in refines[item_id]:
            key = elem.get('property')
            if key:
                val = metadata_text(elem)
                if val:
                    ans[key] = val
    return ans


def properties_for_id_with_scheme(item_id: str | None, prefixes: Prefixes, refines: Refines) -> SchemedProperties:
    ans: SchemedProperties = defaultdict(list)
    if item_id:
        for elem in refines[item_id]:
            key = elem.get('property')
            if key:
                val = metadata_text(elem)
                if val:
                    scheme = elem.get('scheme') or None
                    scheme_ns = None
                    if scheme is not None:
                        p, r = scheme.partition(':')[::2]
                        if p and r:
                            ns = prefixes.get(p)
                            if ns:
                                scheme_ns = ns
                                scheme = r
                    ans[key].append((scheme_ns, scheme, val))
    return ans


def getroot(elem: _Element) -> _Element:
    while True:
        q = elem.getparent()
        if q is None:
            return elem
        elem = q


def ensure_id(elem: _Element) -> str:
    root = getroot(elem)
    eid = elem.get('id')
    if not eid:
        eid = ensure_unique('id', frozenset(XPath('//*/@id')(root)))
        elem.set('id', eid)
    return eid


@overload
def normalize_whitespace(text: str) -> str: ...
@overload
def normalize_whitespace(text: str | None) -> str | None: ...
def normalize_whitespace(text: str | None) -> str | None:
    if not text:
        return text
    return re.sub(r'\s+', ' ', text).strip()


def simple_text[**P](f: Callable[P, str | None]) -> Callable[P, str | None]:
    @wraps(f)
    def wrapper(*args: P.args, **kw: P.kwargs) -> str | None:
        return normalize_whitespace(f(*args, **kw))

    return wrapper


def items_with_property(root: _Element, q: str, prefixes: Prefixes | None = None) -> Iterator[_Element]:
    if prefixes is None:
        prefixes = read_prefixes(root)
    q = expand_prefix(q, known_prefixes).lower()
    for item in XPath('./opf:manifest/opf:item[@properties]')(root):
        for prop in (item.get('properties') or '').lower().split():
            prop = expand_prefix(prop, prefixes)
            if prop == q:
                yield item
                break


# }}}

# Prefixes {{{

# http://www.idpf.org/epub/vocab/package/pfx/

reserved_prefixes = {
    'dcterms': 'http://purl.org/dc/terms/',
    'epubsc': 'http://idpf.org/epub/vocab/sc/#',
    'marc': 'http://id.loc.gov/vocabulary/',
    'media': 'http://www.idpf.org/epub/vocab/overlays/#',
    'onix': 'http://www.editeur.org/ONIX/book/codelists/current.html#',
    'rendition': 'http://www.idpf.org/vocab/rendition/#',
    'schema': 'http://schema.org/',
    'xsd': 'http://www.w3.org/2001/XMLSchema#',
}

CALIBRE_PREFIX = 'https://calibre-ebook.com'
known_prefixes = reserved_prefixes.copy()
known_prefixes['calibre'] = CALIBRE_PREFIX


def parse_prefixes(x: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in re.finditer(r'(\S+): \s*(\S+)', x)}


def read_prefixes(root: _Element) -> Prefixes:
    ans = reserved_prefixes.copy()
    ans.update(parse_prefixes(root.get('prefix') or ''))
    return ans


def expand_prefix(raw: str | None, prefixes: Mapping[str, str]) -> str:
    return regex(r'(\S+)\s*:\s*(\S+)').sub(lambda m: prefixes.get(m.group(1), m.group(1)) + ':' + m.group(2), raw or '')


def ensure_prefix(root: _Element, prefixes: Prefixes | None, prefix: str, value: str | None = None) -> None:
    if prefixes is None:
        prefixes = read_prefixes(root)
    prefixes[prefix] = value or reserved_prefixes[prefix]
    prefixes = {k: v for k, v in prefixes.items() if reserved_prefixes.get(k) != v}
    if prefixes:
        root.set('prefix', ' '.join(f'{k}: {v}' for k, v in prefixes.items()))
    else:
        root.attrib.pop('prefix', None)


# }}}

# Refines {{{


def read_refines(root: _Element) -> Refines:
    ans: Refines = defaultdict(list)
    for meta in XPath('./opf:metadata/opf:meta[@refines]')(root):
        r = meta.get('refines') or ''
        if r.startswith('#'):
            ans[r[1:]].append(meta)
    return ans


def refdef(prop: str, val: str, scheme: str | None = None) -> Refdef:
    return prop, val, scheme


def set_refines(elem: _Element, existing_refines: Refines, *new_refines: Refdef) -> None:
    eid = ensure_id(elem)
    remove_refines(elem, existing_refines)
    for ref in reversed(new_refines):
        prop, val, scheme = ref
        r = elem.makeelement(OPF('meta'))
        r.set('refines', '#' + eid), r.set('property', prop)
        r.text = val.strip()
        if scheme:
            r.set('scheme', scheme)
        p = elem.getparent()
        assert p is not None  # all callers pass elements that are in the metadata element
        p.insert(p.index(elem) + 1, r)


# }}}

# Identifiers {{{


def parse_identifier(ident: _Element, val: str, refines: Refines) -> tuple[str, str] | tuple[None, None]:
    idid = ident.get('id')
    _ident_refines = refines[idid]
    scheme = None
    lval = val.lower()

    def finalize(scheme: str | None, val: str | None, scheme_from_val: bool = False) -> tuple[str, str] | tuple[None, None]:
        if not scheme or not val:
            return None, None
        scheme = scheme.lower()
        if scheme in ('http', 'https'):
            if scheme_from_val:
                return 'url', scheme + ':' + val
            return None, None
        if scheme.startswith('isbn'):
            scheme = 'isbn'
        if scheme == 'isbn':
            val = val.split(':')[-1]
            val = check_isbn(val)
            if val is None:
                return None, None
        return scheme, val

    # Try the OPF 2 style opf:scheme attribute, which will be present, for
    # example, in EPUB 3 files that have had their metadata set by an
    # application that only understands EPUB 2.
    scheme = ident.get(OPF('scheme'))
    if scheme and not lval.startswith('urn:'):
        return finalize(scheme, val)

    # Technically, we should be looking for refines that define the scheme, but
    # the IDioticPF created such a bad spec that they got their own
    # examples wrong, so I cannot be bothered doing this.
    # http://www.idpf.org/epub/301/spec/epub-publications-errata/

    # Parse the value for the scheme
    if lval.startswith('urn:'):
        val = val[4:]

    prefix, rest = val.partition(':')[::2]
    return finalize(prefix, rest, scheme_from_val=True)


def read_identifiers(root: _Element, prefixes: Prefixes, refines: Refines) -> defaultdict[str, list[str]]:
    ans: defaultdict[str, list[str]] = defaultdict(list)
    for ident in XPath('./opf:metadata/dc:identifier')(root):
        val = metadata_text(ident)
        if val:
            scheme, val = parse_identifier(ident, val, refines)
            if scheme and val:
                ans[scheme].append(val)
    return ans


def set_identifiers(root: _Element, prefixes: Prefixes, refines: Refines, new_identifiers: Mapping[str, str], force_identifiers: bool = False) -> None:
    uid = root.get('unique-identifier')
    package_identifier = None
    for ident in XPath('./opf:metadata/dc:identifier')(root):
        if uid is not None and uid == ident.get('id'):
            package_identifier = ident
            continue
        val = metadata_text(ident)
        if not val:
            ident.getparent().remove(ident)
            continue
        scheme, val = parse_identifier(ident, val, refines)
        if not scheme or not val or force_identifiers or scheme in new_identifiers:
            remove_element(ident, refines)
            continue
    metadata = XPath('./opf:metadata')(root)[0]
    for scheme, val in new_identifiers.items():
        ident = metadata.makeelement(DC('identifier'))
        ident.text = f'{scheme}:{val}'
        if package_identifier is None:
            metadata.append(ident)
        else:
            p = package_identifier.getparent()
            p.insert(p.index(package_identifier), ident)


def identifier_writer(name: str) -> Callable[[_Element, Prefixes, Refines, int | str | None], None]:
    # ival is an int for the calibre application id, which is the book id
    def writer(root: _Element, prefixes: Prefixes, refines: Refines, ival: int | str | None = None) -> None:
        uid = root.get('unique-identifier')
        package_identifier = None
        for ident in XPath('./opf:metadata/dc:identifier')(root):
            is_package_id = uid is not None and uid == ident.get('id')
            if is_package_id:
                package_identifier = ident
            val = metadata_text(ident)
            if (val.startswith(name + ':') or ident.get(OPF('scheme')) == name) and not is_package_id:
                remove_element(ident, refines)
        metadata = XPath('./opf:metadata')(root)[0]
        if ival and package_identifier is not None:
            pval = metadata_text(package_identifier)
            if pval and parse_identifier(package_identifier, pval, refines) == (name, str(ival)):
                # The package identifier already has this value, no need to duplicate it
                return
        if ival:
            ident = metadata.makeelement(DC('identifier'))
            ident.text = f'{name}:{ival}'
            if package_identifier is None:
                metadata.append(ident)
            else:
                p = package_identifier.getparent()
                p.insert(p.index(package_identifier), ident)

    return writer


set_application_id = identifier_writer('calibre')
set_uuid = identifier_writer('uuid')

# }}}

# Title {{{


def is_subtitle(title: _Element, refines: Refines) -> bool:
    q = properties_for_id(title.get('id'), refines).get('title-type') or ''
    return 'subtitle' in q or 'sub-title' in q


def main_title_fallback_rank(title: _Element, refines: Refines) -> int:
    # Lower is better. Untyped titles are preferred, then the expanded title,
    # then other types such as collection, short or edition, and last subtitles.
    q = properties_for_id(title.get('id'), refines).get('title-type') or ''
    if not q:
        return 0
    if q == 'expanded':
        return 1
    return 3 if is_subtitle(title, refines) else 2


def find_main_title(root: _Element, refines: Refines, remove_blanks: bool = False) -> _Element | None:
    # Use the title marked as main, falling back to the earliest title with the
    # best main_title_fallback_rank()
    fallback: _Element | None = None
    fallback_rank = 0
    for title in XPath('./opf:metadata/dc:title')(root):
        if not metadata_text(title):
            if remove_blanks:
                remove_element(title, refines)
            continue
        if properties_for_id(title.get('id'), refines).get('title-type') == 'main':
            return title
        rank = main_title_fallback_rank(title, refines)
        if fallback is None or rank < fallback_rank:
            fallback, fallback_rank = title, rank
    return fallback


def find_subtitles(root: _Element, refines: Refines, main_title: _Element | None) -> list[_Element]:
    # The main title is never a subtitle, even when it is the fallback for a
    # book whose titles are all marked as subtitles
    return [title for title in XPath('./opf:metadata/dc:title')(root) if title is not main_title and metadata_text(title) and is_subtitle(title, refines)]


@simple_text
def read_title(root: _Element, prefixes: Prefixes, refines: Refines) -> str | None:
    main_title = find_main_title(root, refines)
    if main_title is None:
        return None
    ans = metadata_text(main_title)
    subtitles = find_subtitles(root, refines, main_title)
    if subtitles:
        ans += ': ' + metadata_text(subtitles[0])
    return ans


@simple_text
def read_title_sort(root: _Element, prefixes: Prefixes, refines: Refines) -> str | None:
    main_title = find_main_title(root, refines)
    if main_title is not None:
        fa = properties_for_id(main_title.get('id'), refines).get('file-as')
        if fa:
            return fa
    # Look for OPF 2.0 style title_sort
    for m in XPath('./opf:metadata/opf:meta[@name="calibre:title_sort"]')(root):
        ans = m.get('content')
        if ans:
            return ans


def set_title(root: _Element, prefixes: Prefixes, refines: Refines, title: str | None, title_sort: str | None = None) -> None:
    main_title = find_main_title(root, refines, remove_blanks=True)
    # The new title includes the subtitle, so remove all subtitles, otherwise
    # the next one would be appended to the title when it is read back
    for st in find_subtitles(root, refines, main_title):
        remove_element(st, refines)
    if main_title is None:
        m = XPath('./opf:metadata')(root)[0]
        main_title = m.makeelement(DC('title'))
        m.insert(0, main_title)
    set_metadata_text(main_title, title or None)
    ts = [refdef('file-as', title_sort)] if title_sort else ()
    set_refines(main_title, refines, refdef('title-type', 'main'), *ts)
    for m in XPath('./opf:metadata/opf:meta[@name="calibre:title_sort"]')(root):
        remove_element(m, refines)


# }}}

# Languages {{{


def read_languages(root: _Element, prefixes: Prefixes, refines: Refines) -> list[str]:
    ans: list[str] = []
    for lang in XPath('./opf:metadata/dc:language')(root):
        val = canonicalize_lang(metadata_text(lang))
        if val and val not in ans and val != 'und':
            ans.append(val)
    return uniq(ans)


def set_languages(root: _Element, prefixes: Prefixes, refines: Refines, languages: Iterable[str]) -> None:
    opf_languages: list[str] = []
    for lang in XPath('./opf:metadata/dc:language')(root):
        remove_element(lang, refines)
        val = metadata_text(lang)
        if val:
            opf_languages.append(val)
    languages = list(filter(lambda x: x and x != 'und', normalize_languages(opf_languages, languages)))
    if not languages:
        # EPUB spec says dc:language is required
        languages = ['und']
    metadata = XPath('./opf:metadata')(root)[0]
    for lang in uniq(languages):
        l = metadata.makeelement(DC('language'))
        l.text = lang
        metadata.append(l)


# }}}

# Creator/Contributor {{{


class Author(NamedTuple):
    name: str
    sort: str | None
    seq: int = 0


def is_relators_role(props: SchemedProperties, q: str) -> bool:
    roles = props.get('role')
    assert roles is not None  # all callers check that props has a role
    for role in roles:
        if role:  # ty: ignore[redundant-condition]
            scheme_ns, scheme, role = role
            if role.lower() == q and (scheme_ns is None or (scheme_ns, scheme) == (reserved_prefixes['marc'], 'relators')):
                return True
    return False


def remove_role(item: _Element, role: str, prefixes: Prefixes, refines: Refines) -> bool:
    """
    Remove role from item, if item has other roles as well. Return False, leaving item unchanged, if it has no other roles,
    in which case the caller should remove the whole item.
    """
    item_id = item.get('id')
    props = properties_for_id_with_scheme(item_id, prefixes, refines)
    matches = [is_relators_role(defaultdict(list, role=[r]), role) for r in props.get('role', [])]
    opf_role = (item.get(OPF('role')) or '').lower()
    if all(matches) and opf_role in ('', role):
        return False
    if opf_role == role:
        del item.attrib[OPF('role')]
    role_metas = [m for m in refines[item_id] if m.get('property') == 'role' and metadata_text(m)]
    for meta, matched in zip(role_metas, matches):
        if matched:
            refines[item_id].remove(meta)
            remove_element(meta, refines)
    return True


def read_authors(root: _Element, prefixes: Prefixes, refines: Refines) -> list[Author]:
    roled_authors: list[Author] = []
    unroled_authors: list[Author] = []
    editors_map: dict[str, Author] = {}

    def author(item: _Element, props: SchemedProperties, val: str) -> Author:
        aus = None
        file_as = props.get('file-as')
        if file_as:
            aus = file_as[0][-1]
        else:
            aus = item.get(OPF('file-as')) or None
        seq = 0
        ds = props.get('display-seq')
        with suppress(Exception):
            seq = int(ds[0][-1])  # ty: ignore[not-subscriptable] the TypeError when ds is None is suppressed
        return Author(normalize_whitespace(val), normalize_whitespace(aus), seq)

    for item in XPath('./opf:metadata/dc:creator')(root):
        val = metadata_text(item)
        if val:
            props = properties_for_id_with_scheme(item.get('id'), prefixes, refines)
            role = props.get('role')
            opf_role = item.get(OPF('role'))
            if role:
                if is_relators_role(props, 'aut'):
                    roled_authors.append(author(item, props, val))
                if is_relators_role(props, 'edt'):
                    # See https://bugs.launchpad.net/calibre/+bug/1950579
                    a = author(item, props, val)
                    editors_map[a.name] = a
            elif opf_role:
                if opf_role.lower() == 'aut':
                    roled_authors.append(author(item, props, val))
            else:
                unroled_authors.append(author(item, props, val))

    if roled_authors or unroled_authors:
        ans = uniq(roled_authors or unroled_authors)
    else:
        ans = uniq(editors_map.values())
    ans.sort(key=attrgetter('seq'))
    return ans


def set_authors(root: _Element, prefixes: Prefixes, refines: Refines, authors: Iterable[Author]) -> None:
    ensure_prefix(root, prefixes, 'marc')
    removals: list[_Element] = []
    for role in ('aut', 'edt'):
        for item in XPath('./opf:metadata/dc:creator')(root):
            props = properties_for_id_with_scheme(item.get('id'), prefixes, refines)
            opf_role = (item.get(OPF('role')) or '').lower()
            # Must match what read_authors() considers to have this role
            if is_relators_role(props, role) if props.get('role') else opf_role in ('', role):
                removals.append(item)
        if removals:
            break
    # Creators that have other roles as well, such as illustrator, must be kept
    kept: dict[str, _Element] = {}
    for item in removals:
        if remove_role(item, role, prefixes, refines):
            kept.setdefault(normalize_whitespace(metadata_text(item)), item)
        else:
            remove_element(item, refines)
    metadata = XPath('./opf:metadata')(root)[0]
    for author in authors:
        if author.name:
            a = kept.pop(normalize_whitespace(author.name), None)
            if a is None:
                a = metadata.makeelement(DC('creator'))
            aid = ensure_id(a)
            # Remove the old author specific data from a re-used element
            a.attrib.pop(OPF('file-as'), None)
            for m in tuple(refines.get(aid, ())):
                if m.get('property') in ('file-as', 'display-seq'):
                    refines[aid].remove(m)
                    remove_element(m, refines)
            set_metadata_text(a, author.name)
            metadata.append(a)  # this moves a re-used element, preserving the order of authors
            m = metadata.makeelement(OPF('meta'), attrib={'refines': '#' + aid, 'property': 'role', 'scheme': 'marc:relators'})
            m.text = 'aut'
            metadata.append(m)
            if author.sort:
                m = metadata.makeelement(OPF('meta'), attrib={'refines': '#' + aid, 'property': 'file-as'})
                m.text = author.sort
                metadata.append(m)


def read_book_producers(root: _Element, prefixes: Prefixes, refines: Refines) -> list[str]:
    ans: list[str] = []
    for item in XPath('./opf:metadata/dc:contributor')(root):
        val = metadata_text(item)
        if val:
            props = properties_for_id_with_scheme(item.get('id'), prefixes, refines)
            role = props.get('role')
            opf_role = item.get(OPF('role'))
            if role:
                if is_relators_role(props, 'bkp'):
                    ans.append(normalize_whitespace(val))
            elif opf_role and opf_role.lower() == 'bkp':
                ans.append(normalize_whitespace(val))
    return ans


def set_book_producers(root: _Element, prefixes: Prefixes, refines: Refines, producers: Iterable[str | None]) -> None:
    for item in XPath('./opf:metadata/dc:contributor')(root):
        props = properties_for_id_with_scheme(item.get('id'), prefixes, refines)
        opf_role = (item.get(OPF('role')) or '').lower()
        # Must match what read_book_producers() considers a producer
        if not (is_relators_role(props, 'bkp') if props.get('role') else opf_role == 'bkp'):
            continue
        if not remove_role(item, 'bkp', prefixes, refines):
            remove_element(item, refines)
    metadata = XPath('./opf:metadata')(root)[0]
    for bkp in producers:
        if bkp:
            a = metadata.makeelement(DC('contributor'))
            aid = ensure_id(a)
            a.text = bkp
            metadata.append(a)
            m = metadata.makeelement(OPF('meta'), attrib={'refines': '#' + aid, 'property': 'role', 'scheme': 'marc:relators'})
            m.text = 'bkp'
            metadata.append(m)


# }}}

# Dates {{{


def parse_date(raw: str, is_w3cdtf: bool = False) -> datetime:
    raw = raw.strip()
    if is_w3cdtf:
        ans = parse_iso8601(raw, assume_utc=True)
        if 'T' not in raw and ' ' not in raw:
            ans = fix_only_date(ans)
    else:
        ans = parse_date_(raw, assume_utc=True)
        if ' ' not in raw and 'T' not in raw and (ans.hour, ans.minute, ans.second) == (0, 0, 0):
            ans = fix_only_date(ans)
    return ans


def read_pubdate(root: _Element, prefixes: Prefixes, refines: Refines) -> datetime | None:
    for date in XPath('./opf:metadata/dc:date')(root):
        val = metadata_text(date)
        if val:
            try:
                return parse_date(val)
            except Exception:
                continue


def set_pubdate(root: _Element, prefixes: Prefixes, refines: Refines, val: datetime | None) -> None:
    for date in XPath('./opf:metadata/dc:date')(root):
        remove_element(date, refines)
    if not is_date_undefined(val):
        assert val is not None  # is_date_undefined(None) is True
        sval = isoformat(val)
        m = XPath('./opf:metadata')(root)[0]
        d = m.makeelement(DC('date'))
        d.text = sval
        m.append(d)


def read_timestamp(root: _Element, prefixes: Prefixes, refines: Refines) -> datetime | None:
    pq = f'{CALIBRE_PREFIX}:timestamp'
    sq = '{}:w3cdtf'.format(reserved_prefixes['dcterms'])
    for meta in XPath('./opf:metadata/opf:meta[@property]')(root):
        val = metadata_text(meta)
        if val:
            prop = expand_prefix(meta.get('property'), prefixes)
            if prop.lower() == pq:
                scheme = expand_prefix(meta.get('scheme'), prefixes).lower()
                try:
                    return parse_date(val, is_w3cdtf=scheme == sq)
                except Exception:
                    continue
    for meta in XPath('./opf:metadata/opf:meta[@name="calibre:timestamp"]')(root):
        val = meta.get('content')
        if val:
            try:
                return parse_date(val, is_w3cdtf=True)
            except Exception:
                continue


def create_timestamp(root: _Element, prefixes: Prefixes, m: _Element, val: datetime | None) -> None:
    if not is_date_undefined(val):
        assert val is not None  # is_date_undefined(None) is True
        ensure_prefix(root, prefixes, 'calibre', CALIBRE_PREFIX)
        ensure_prefix(root, prefixes, 'dcterms')
        sval = w3cdtf(val)
        d = m.makeelement(OPF('meta'), attrib={'property': 'calibre:timestamp', 'scheme': 'dcterms:W3CDTF'})
        d.text = sval
        m.append(d)


def set_timestamp(root: _Element, prefixes: Prefixes, refines: Refines, val: datetime | None) -> None:
    pq = f'{CALIBRE_PREFIX}:timestamp'
    for meta in XPath('./opf:metadata/opf:meta')(root):
        prop = expand_prefix(meta.get('property'), prefixes)
        if prop.lower() == pq or meta.get('name') == 'calibre:timestamp':
            remove_element(meta, refines)
    create_timestamp(root, prefixes, XPath('./opf:metadata')(root)[0], val)


def read_last_modified(root: _Element, prefixes: Prefixes, refines: Refines) -> datetime | None:
    pq = '{}:modified'.format(reserved_prefixes['dcterms'])
    sq = '{}:w3cdtf'.format(reserved_prefixes['dcterms'])
    for meta in XPath('./opf:metadata/opf:meta[@property]')(root):
        val = metadata_text(meta)
        if val:
            prop = expand_prefix(meta.get('property'), prefixes)
            if prop.lower() == pq:
                scheme = expand_prefix(meta.get('scheme'), prefixes).lower()
                try:
                    return parse_date(val, is_w3cdtf=scheme == sq)
                except Exception:
                    continue


def set_last_modified(root: _Element, prefixes: Prefixes, refines: Refines, val: datetime | None = None) -> None:
    pq = '{}:modified'.format(reserved_prefixes['dcterms'])
    sval = w3cdtf(val or utcnow())
    for meta in XPath('./opf:metadata/opf:meta[@property]')(root):
        prop = expand_prefix(meta.get('property'), prefixes)
        if prop.lower() == pq:
            iid = meta.get('id')
            if not iid or not refines[iid]:
                break
    else:
        ensure_prefix(root, prefixes, 'dcterms')
        m = XPath('./opf:metadata')(root)[0]
        meta = m.makeelement(OPF('meta'), attrib={'property': 'dcterms:modified', 'scheme': 'dcterms:W3CDTF'})
        m.append(meta)
    set_metadata_text(meta, sval)


# }}}

# Comments {{{


def read_comments(root: _Element, prefixes: Prefixes, refines: Refines) -> str:
    ans = ''
    for dc in XPath('./opf:metadata/dc:description')(root):
        val = metadata_text(dc)
        if val:
            ans += '\n' + val
    return ans.strip()


def set_comments(root: _Element, prefixes: Prefixes, refines: Refines, val: str | None) -> None:
    for dc in XPath('./opf:metadata/dc:description')(root):
        remove_element(dc, refines)
    m = XPath('./opf:metadata')(root)[0]
    if val:
        val = val.strip()
        if val:
            c = m.makeelement(DC('description'))
            c.text = val
            m.append(c)


# }}}

# Publisher {{{


@simple_text
def read_publisher(root: _Element, prefixes: Prefixes, refines: Refines) -> str | None:
    for dc in XPath('./opf:metadata/dc:publisher')(root):
        val = metadata_text(dc)
        if val:
            return val


def set_publisher(root: _Element, prefixes: Prefixes, refines: Refines, val: str | None) -> None:
    for dc in XPath('./opf:metadata/dc:publisher')(root):
        remove_element(dc, refines)
    m = XPath('./opf:metadata')(root)[0]
    if val:
        val = val.strip()
        if val:
            c = m.makeelement(DC('publisher'))
            c.text = normalize_whitespace(val)
            m.append(c)


# }}}

# Tags {{{


def read_tags(root: _Element, prefixes: Prefixes, refines: Refines) -> list[str]:
    ans: list[str | None] = []
    for dc in XPath('./opf:metadata/dc:subject')(root):
        ans.extend(map(normalize_whitespace, metadata_text(dc).split(',')))
    return uniq(list(filter(None, ans)))


def set_tags(root: _Element, prefixes: Prefixes, refines: Refines, val: Iterable[str] | None) -> None:
    for dc in XPath('./opf:metadata/dc:subject')(root):
        remove_element(dc, refines)
    m = XPath('./opf:metadata')(root)[0]
    if val:
        val = uniq(list(filter(None, val)))
        for x in val:
            c = m.makeelement(DC('subject'))
            c.text = normalize_whitespace(x)
            if c.text:
                m.append(c)


# }}}

# Rating {{{


def read_rating(root: _Element, prefixes: Prefixes, refines: Refines) -> float | None:
    pq = f'{CALIBRE_PREFIX}:rating'
    for meta in XPath('./opf:metadata/opf:meta[@property]')(root):
        val = metadata_text(meta)
        if val:
            prop = expand_prefix(meta.get('property'), prefixes)
            if prop.lower() == pq:
                try:
                    return float(val)
                except Exception:
                    continue
    for meta in XPath('./opf:metadata/opf:meta[@name="calibre:rating"]')(root):
        val = meta.get('content')
        if val:
            try:
                return float(val)
            except Exception:
                continue


def create_rating(root: _Element, prefixes: Prefixes, val: str) -> None:
    ensure_prefix(root, prefixes, 'calibre', CALIBRE_PREFIX)
    m = XPath('./opf:metadata')(root)[0]
    d = m.makeelement(OPF('meta'), attrib={'property': 'calibre:rating'})
    d.text = val
    m.append(d)


def set_rating(root: _Element, prefixes: Prefixes, refines: Refines, val: float | None) -> None:
    pq = f'{CALIBRE_PREFIX}:rating'
    for meta in XPath('./opf:metadata/opf:meta[@name="calibre:rating"]')(root):
        remove_element(meta, refines)
    for meta in XPath('./opf:metadata/opf:meta[@property]')(root):
        prop = expand_prefix(meta.get('property'), prefixes)
        if prop.lower() == pq:
            remove_element(meta, refines)
    if val:
        create_rating(root, prefixes, f'{float(val):.2g}')


# }}}

# Series {{{


def series_collections(root: _Element, refines: Refines) -> Iterator[tuple[_Element, str, float]]:
    # A collection can itself belong to a series, which says nothing about the
    # book's position in a series. All other memberships are treated as the
    # book's, as some files have them refine, for example, the title.
    collections = XPath('./opf:metadata/opf:meta[@property="belongs-to-collection"]')(root)
    nested = {'#' + meta.get('id', '') for meta in collections if meta.get('id')}
    for meta in collections:
        if not meta.get('id') or meta.get('refines') in nested:
            continue
        props = properties_for_id(meta.get('id'), refines)
        if props.get('collection-type') == 'series':
            try:
                index = float(props.get('group-position', '1'))
            except ValueError:
                index = 1.0
            yield meta, normalize_whitespace(metadata_text(meta)), index


def read_series(root: _Element, prefixes: Prefixes, refines: Refines) -> tuple[str | None, float]:
    for _meta, name, index in series_collections(root, refines):
        if name:
            return name, index
    series_index = 1.0
    for si in XPath('./opf:metadata/opf:meta[@name="calibre:series_index"]/@content')(root):
        try:
            series_index = float(si)
            break
        except Exception:
            pass
    for s in XPath('./opf:metadata/opf:meta[@name="calibre:series"]/@content')(root):
        s = normalize_whitespace(s)
        if s:
            return s, series_index
    return None, series_index


def create_series(root: _Element, refines: Refines, series: str, series_index: str, before: _Element | None = None) -> None:
    m = XPath('./opf:metadata')(root)[0]
    d = m.makeelement(OPF('meta'), attrib={'property': 'belongs-to-collection'})
    d.text = series
    if before is None:
        m.append(d)
    else:
        before.addprevious(d)
    set_refines(d, refines, refdef('collection-type', 'series'), refdef('group-position', series_index))


def set_series_position(meta: _Element, refines: Refines, index: float) -> None:
    eid = ensure_id(meta)
    for pos in reversed(refines[eid]):
        if pos.get('property') == 'group-position':
            set_metadata_text(pos, fmt_sidx(index))
            return
    pos = meta.makeelement(OPF('meta'), attrib={'property': 'group-position', 'refines': '#' + eid})
    pos.text = fmt_sidx(index)
    meta.addnext(pos)
    refines[eid].append(pos)


def remove_collections(root: _Element, refines: Refines, pending: list[_Element]) -> None:
    # A collection may be refined by both meta and link elements, which in
    # turn can have refinements of their own. Only meta is indexed in refines.
    links: defaultdict[str, list[_Element]] = defaultdict(list)
    for link in XPath('./opf:metadata/opf:link[starts-with(@refines, "#")]')(root):
        links[link.attrib['refines'][1:]].append(link)
    while pending:
        elem = pending.pop()
        if eid := elem.get('id'):
            pending.extend(refines.pop(eid, ()))
            pending.extend(links.pop(eid, ()))
        parent = elem.getparent()
        if parent is not None:
            parent.remove(elem)
        # Keep the index valid for the other writers that share it
        target = elem.get('refines') or ''
        if target.startswith('#') and elem in (siblings := refines.get(target[1:], [])):
            siblings.remove(elem)


def set_series(root: _Element, prefixes: Prefixes, refines: Refines, series: str | None, series_index: float) -> None:
    for meta in XPath('./opf:metadata/opf:meta[@name="calibre:series" or @name="calibre:series_index"]')(root):
        remove_element(meta, refines)
    collections = list(series_collections(root, refines))
    series = normalize_whitespace(series)
    if not series:
        remove_collections(root, refines, [meta for meta, _name, _index in collections])
        return

    # calibre displays the first series. Leave independent collections alone
    # and retain the identifier and alternate names of an existing series.
    primary = next((meta for meta, name, _index in collections if name), None)
    # A change of case only is still the same series, but prefer an exact match
    match = next((c for c in collections if c[1] == series), None)
    if match is None:
        lname = icu_lower(series)
        match = next((c for c in collections if icu_lower(c[1]) == lname), None)
    if match is None:
        create_series(root, refines, series, fmt_sidx(series_index), before=primary)
    else:
        meta, name, index = match
        if name != series:
            set_metadata_text(meta, series)
        if index != series_index:
            set_series_position(meta, refines, series_index)
        if meta is primary:
            return
        assert primary is not None
        primary.addprevious(meta)
    if primary is not None:
        remove_collections(root, refines, [primary])


# }}}

# User metadata {{{


def dict_reader(name: str, load: Callable[[str], object] = json.loads, try2: bool = True) -> DictReader:
    pq = f'{CALIBRE_PREFIX}:{name}'

    def reader(root: _Element, prefixes: Prefixes, refines: Refines) -> MetadataDict | None:
        for meta in XPath('./opf:metadata/opf:meta[@property]')(root):
            val = metadata_text(meta)
            if val:
                prop = expand_prefix(meta.get('property'), prefixes)
                if prop.lower() == pq:
                    try:
                        ans = load(val)
                        if isinstance(ans, dict):
                            return ans
                    except Exception:
                        continue
        if try2:
            for meta in XPath(f'./opf:metadata/opf:meta[@name="calibre:{name}"]')(root):
                val = meta.get('content')
                if val:
                    try:
                        ans = load(val)
                        if isinstance(ans, dict):
                            return ans
                    except Exception:
                        continue

    return reader


read_user_categories = dict_reader('user_categories')
_read_link_maps = dict_reader('link_maps')
_read_author_link_map = dict_reader('author_link_map')


def read_link_maps(root: _Element, prefixes: Prefixes, refines: Refines) -> MetadataDict | None:
    ans = _read_link_maps(root, prefixes, refines)
    if ans is not None:
        return ans
    ans = _read_author_link_map(root, prefixes, refines)
    if ans:
        ans = {k: v for k, v in ans.items() if v}
        if ans:
            return {'authors': ans}


def dict_writer(name: str, serialize: Callable[[Mapping[str, object]], str] = dump_dict, remove2: bool = True, extra_remove: str = '') -> DictWriter:
    pq = f'{CALIBRE_PREFIX}:{name}'

    def writer(root: _Element, prefixes: Prefixes, refines: Refines, val: Mapping[str, object] | None) -> None:
        if remove2:
            for meta in XPath(f'./opf:metadata/opf:meta[@name="calibre:{name}"]')(root):
                remove_element(meta, refines)
        if extra_remove:
            for meta in XPath(f'./opf:metadata/opf:meta[@name="calibre:{extra_remove}"]')(root):
                remove_element(meta, refines)
        for meta in XPath('./opf:metadata/opf:meta[@property]')(root):
            prop = expand_prefix(meta.get('property'), prefixes)
            if prop.lower() == pq:
                remove_element(meta, refines)
        if val:
            ensure_prefix(root, prefixes, 'calibre', CALIBRE_PREFIX)
            m = XPath('./opf:metadata')(root)[0]
            d = m.makeelement(OPF('meta'), attrib={'property': f'calibre:{name}'})
            d.text = serialize(val)
            m.append(d)

    return writer


set_user_categories = dict_writer('user_categories')
set_link_maps = dict_writer('link_maps', extra_remove='author_link_map')


def deserialize_user_metadata(val: str) -> dict[str, MetadataDict]:
    val = json.loads(val, object_hook=from_json)
    ans: dict[str, MetadataDict] = {}
    for name, fm in val.items():
        decode_is_multiple(fm)
        disable_composite_evaluation(fm)
        ans[name] = fm
    return ans


read_user_metadata3 = dict_reader('user_metadata', load=deserialize_user_metadata, try2=False)


def read_user_metadata2(root: _Element, remove_tags: bool = False) -> dict[str, MetadataDict]:
    ans: dict[str, MetadataDict] = {}
    for meta in XPath('./opf:metadata/opf:meta[starts-with(@name, "calibre:user_metadata:")]')(root):
        name = meta.get('name')
        name = ':'.join(name.split(':')[2:])
        if not name or not name.startswith('#'):
            continue
        fm = meta.get('content')
        if remove_tags:
            meta.getparent().remove(meta)
        try:
            fm = json.loads(fm, object_hook=from_json)
            decode_is_multiple(fm)
            disable_composite_evaluation(fm)
            ans[name] = fm
        except Exception:
            prints('Failed to read user metadata:', name)
            import traceback

            traceback.print_exc()
            continue
    return ans


def read_user_metadata(root: _Element, prefixes: Prefixes, refines: Refines) -> dict[str, MetadataDict]:
    # read_user_metadata3 uses deserialize_user_metadata() so it returns a dict of field metadata dicts
    return cast('dict[str, MetadataDict] | None', read_user_metadata3(root, prefixes, refines)) or read_user_metadata2(root)


def serialize_user_metadata(val: Mapping[str, object]) -> str:
    return json.dumps(object_to_unicode(val), ensure_ascii=False, default=to_json, indent=2, sort_keys=True)


set_user_metadata3 = dict_writer('user_metadata', serialize=serialize_user_metadata, remove2=False)


def set_user_metadata(root: _Element, prefixes: Prefixes, refines: Refines, val: Mapping[str, Mapping[str, object]] | None) -> None:
    for meta in XPath('./opf:metadata/opf:meta[starts-with(@name, "calibre:user_metadata:")]')(root):
        remove_element(meta, refines)
    if val:
        nval: dict[str, MetadataDict] = {}
        for name, ufm in val.items():
            # shallow copy, the serialized form is not a FieldMetadataDict, see encode_is_multiple()
            fm: MetadataDict = dict(ufm)
            if fm.get('datatype', 'text') == 'composite' and not cast(  # the display entry of field metadata is always a dict
                'MetadataDict', fm.get('display', {})
            ).get('composite_store_template_value_in_opf', True):
                fm['#value#'] = ''
            encode_is_multiple(fm)
            nval[name] = fm
        set_user_metadata3(root, prefixes, refines, nval)


# }}}

# Covers {{{


def read_raster_cover(root: _Element, prefixes: Prefixes, refines: Refines) -> str | None:

    def get_href(item: _Element) -> str | None:
        mt = item.get('media-type')
        if mt and 'xml' not in mt and 'html' not in mt:
            href = item.get('href')
            if href:
                return href

    for item in items_with_property(root, 'cover-image', prefixes):
        href = get_href(item)
        if href:
            return href

    id_map = {item.get('id', ''): item for item in XPath('./opf:manifest/opf:item[@id and @href and @media-type]')(root)}

    for item_id in XPath('./opf:metadata/opf:meta[@name="cover"]/@content')(root):
        if (item := id_map.get(item_id)) is not None and (href := get_href(item)):
            return href

    images = ('image/jpeg', 'image/webp', 'image/png')
    for item_id in XPath('./opf:spine/opf:itemref/@idref')(root):
        if (item := id_map.get(item_id)) is not None and item.get('media-type') in images and (href := get_href(item)):
            return href
        break


def set_unique_property(property_name: str, root: _Element, prefixes: Prefixes, href: str) -> bool:
    changed = False
    for item in items_with_property(root, property_name, prefixes):
        prop = normalize_whitespace(item.get('properties', '').replace(property_name, ''))
        changed = True
        if prop:
            item.set('properties', prop)
        else:
            del item.attrib['properties']
    for item in XPath('./opf:manifest/opf:item')(root):
        if item.get('href') == href:
            changed = True
            item.set('properties', normalize_whitespace((item.get('properties') or '') + f' {property_name}'))
    return changed


def ensure_is_only_raster_cover(root: _Element, prefixes: Prefixes, refines: Refines, raster_cover_item_href: str) -> None:
    for item in XPath('./opf:metadata/opf:meta[@name="cover"]')(root):
        remove_element(item, refines)
    set_unique_property('cover-image', root, prefixes, raster_cover_item_href)


# }}}

# Reading/setting Metadata objects {{{


def first_spine_item(root: _Element, prefixes: Prefixes, refines: Refines) -> str | None:
    for i in XPath('./opf:spine/opf:itemref/@idref')(root):
        for item in XPath('./opf:manifest/opf:item')(root):
            if item.get('id') == i:
                return item.get('href') or None


def set_last_modified_in_opf(root: _Element) -> None:
    prefixes, refines = read_prefixes(root), read_refines(root)
    set_last_modified(root, prefixes, refines)


type ExtraData = tuple[Metadata, OPFVersion | None, str | None, str | None]


@overload
def read_metadata(root: _Element, ver: OPFVersion | None = None, return_extra_data: Literal[False] = False) -> Metadata: ...
@overload
def read_metadata(root: _Element, ver: OPFVersion | None, return_extra_data: Literal[True]) -> ExtraData: ...
@overload
def read_metadata(root: _Element, ver: OPFVersion | None = None, *, return_extra_data: Literal[True]) -> ExtraData: ...
def read_metadata(root: _Element, ver: OPFVersion | None = None, return_extra_data: bool = False) -> Metadata | ExtraData:
    ans = Metadata(_('Unknown'), [_('Unknown')])
    prefixes, refines = read_prefixes(root), read_refines(root)
    identifiers = read_identifiers(root, prefixes, refines)
    ids: dict[str, str] = {}
    for key, vals in identifiers.items():
        if key == 'calibre':
            ans.application_id = vals[0]
        elif key == 'uuid':
            ans.uuid = vals[0]
        else:
            ids[key] = vals[0]
    ans.set_identifiers(ids)
    ans.title = read_title(root, prefixes, refines) or ans.title
    ans.title_sort = read_title_sort(root, prefixes, refines) or ans.title_sort
    ans.languages = read_languages(root, prefixes, refines) or ans.languages
    auts: list[str] = []
    aus: list[str | None] = []
    for a in read_authors(root, prefixes, refines):
        auts.append(a.name), aus.append(a.sort)
    ans.authors = auts or ans.authors
    ans.author_sort = authors_to_string(aus) or ans.author_sort
    bkp = read_book_producers(root, prefixes, refines)
    if bkp:
        if bkp[0]:
            ans.book_producer = bkp[0]
    pd = read_pubdate(root, prefixes, refines)
    if not is_date_undefined(pd):
        ans.pubdate = pd
    ts = read_timestamp(root, prefixes, refines)
    if not is_date_undefined(ts):
        ans.timestamp = ts
    lm = read_last_modified(root, prefixes, refines)
    if not is_date_undefined(lm):
        ans.last_modified = lm
    ans.comments = read_comments(root, prefixes, refines) or ans.comments
    ans.publisher = read_publisher(root, prefixes, refines) or ans.publisher
    ans.tags = read_tags(root, prefixes, refines) or ans.tags
    ans.rating = read_rating(root, prefixes, refines) or ans.rating
    s, si = read_series(root, prefixes, refines)
    if s:
        ans.series, ans.series_index = s, si
    # set() as these are unverified JSON dicts from the OPF
    ans.set('link_maps', read_link_maps(root, prefixes, refines) or ans.link_maps)
    ans.set('user_categories', read_user_categories(root, prefixes, refines) or ans.user_categories)
    for name, fm in (read_user_metadata(root, prefixes, refines) or {}).items():
        try:
            ans.set_user_metadata(name, fm)
        except Exception:
            import traceback

            traceback.print_exc()
    if return_extra_data:
        return ans, ver, read_raster_cover(root, prefixes, refines), first_spine_item(root, prefixes, refines)
    return ans


def get_metadata(stream: str | bytes | SupportsRead[bytes]) -> Metadata:
    root = parse_opf(stream)
    return read_metadata(root)


def apply_metadata(
    root: _Element,
    mi: Metadata,
    cover_prefix: str = '',
    cover_data: bytes | None = None,
    apply_null: bool = False,
    update_timestamp: bool = False,
    force_identifiers: bool = False,
    add_missing_cover: bool = True,
    null_fields: Collection[str] = (),
) -> str | None:
    prefixes, refines = read_prefixes(root), read_refines(root)
    current_mi = read_metadata(root)
    remove_null = null_remover(apply_null, null_fields)

    def ok(x: str) -> bool:
        return remove_null(x) or not mi.is_null(x)

    if ok('identifiers') or force_identifiers:
        # When forced, an empty map means remove all identifiers
        set_identifiers(root, prefixes, refines, mi.identifiers, force_identifiers=force_identifiers)
    if ok('title'):
        set_title(root, prefixes, refines, mi.title, mi.title_sort)
    if ok('languages'):
        set_languages(root, prefixes, refines, mi.languages)
    if ok('book_producer'):
        set_book_producers(root, prefixes, refines, (mi.book_producer,))
    aus = string_to_authors(mi.author_sort or '')
    authors: list[Author] = []
    for i, aut in enumerate(mi.authors):
        authors.append(Author(aut, aus[i] if i < len(aus) else None))
    if authors or apply_null:
        set_authors(root, prefixes, refines, authors)
    if ok('pubdate'):
        set_pubdate(root, prefixes, refines, mi.pubdate)
    if update_timestamp and mi.timestamp is not None:
        set_timestamp(root, prefixes, refines, mi.timestamp)
    if ok('comments'):
        set_comments(root, prefixes, refines, mi.comments)
    if ok('publisher'):
        set_publisher(root, prefixes, refines, mi.publisher)
    if ok('tags'):
        set_tags(root, prefixes, refines, mi.tags)
    if ok('rating') and (not mi.rating or float(mi.rating) > 0.1):
        set_rating(root, prefixes, refines, mi.rating)
    if ok('series'):
        sidx = mi.series_index if isinstance(mi.series_index, (int, float)) else 1.0
        set_series(root, prefixes, refines, mi.series, sidx)
    if ok('link_maps'):
        set_link_maps(root, prefixes, refines, getattr(mi, 'link_maps', None))
    if ok('user_categories'):
        set_user_categories(root, prefixes, refines, getattr(mi, 'user_categories', None))
    # We ignore apply_null for the next two to match the behavior with opf2.py
    if mi.application_id:
        set_application_id(root, prefixes, refines, mi.application_id)
    if mi.uuid:
        set_uuid(root, prefixes, refines, mi.uuid)
    current_mi.remove_stale_user_metadata(mi)
    new_user_metadata, current_user_metadata = mi.get_all_user_metadata(True), current_mi.get_all_user_metadata(True)
    missing = object()
    for key in tuple(new_user_metadata):
        meta = new_user_metadata.get(key)
        if meta is None:
            if apply_null:
                new_user_metadata[key] = None  # ty: ignore[invalid-assignment] harmless as new_user_metadata is not used after this loop
            continue
        dt = meta.get('datatype')
        if dt == 'text' and meta.get('is_multiple'):
            val = mi.get(key, [])
            if val or apply_null:
                current_user_metadata[key] = meta
        elif dt in {'int', 'float', 'bool'}:
            val = mi.get(key, missing)
            if val is missing:
                if apply_null:
                    current_user_metadata[key] = meta
            elif apply_null or val is not None:
                current_user_metadata[key] = meta
        elif apply_null or not mi.is_null(key):
            current_user_metadata[key] = meta

    set_user_metadata(root, prefixes, refines, current_user_metadata)
    raster_cover = read_raster_cover(root, prefixes, refines)
    if not raster_cover and cover_data and add_missing_cover:
        if cover_prefix and not cover_prefix.endswith('/'):
            cover_prefix += '/'
        name = cover_prefix + 'cover.jpg'
        i = create_manifest_item(root, name, 'cover')
        if i is not None:
            ensure_is_only_raster_cover(root, prefixes, refines, name)
            raster_cover = name

    pretty_print_opf(root)
    return raster_cover


def set_metadata(
    stream: str | bytes | SupportsRead[bytes],
    mi: Metadata,
    cover_prefix: str = '',
    cover_data: bytes | None = None,
    apply_null: bool = False,
    update_timestamp: bool = False,
    force_identifiers: bool = False,
    add_missing_cover: bool = True,
    null_fields: Collection[str] = (),
) -> str | None:
    root = parse_opf(stream)
    return apply_metadata(
        root,
        mi,
        cover_prefix=cover_prefix,
        cover_data=cover_data,
        apply_null=apply_null,
        null_fields=null_fields,
        update_timestamp=update_timestamp,
        force_identifiers=force_identifiers,
    )


# }}}

if __name__ == '__main__':
    import sys

    with open(sys.argv[-1], 'rb') as f:
        print(get_metadata(f))
