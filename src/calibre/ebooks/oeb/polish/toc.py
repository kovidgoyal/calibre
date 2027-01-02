#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import re
from collections import Counter, OrderedDict
from copy import deepcopy
from functools import partial
from operator import itemgetter
from typing import TYPE_CHECKING, NamedTuple, cast, overload
from urllib.parse import unquote, urlparse

from lxml import etree
from lxml.builder import ElementMaker

from calibre import __version__
from calibre.ebooks.oeb.base import EPUB_NS, NCX, NCX_NS, OEB_DOCS, XHTML, XHTML_NS, XML, XML_NS, XPath, barename, serialize, uuid_id, xml2text
from calibre.ebooks.oeb.polish.accessibility import role_for
from calibre.ebooks.oeb.polish.container import OPF_NAMESPACES
from calibre.ebooks.oeb.polish.errors import MalformedMarkup
from calibre.ebooks.oeb.polish.opf import get_book_language, set_guide_item
from calibre.ebooks.oeb.polish.pretty import pretty_html_tree, pretty_xml_tree
from calibre.ebooks.oeb.polish.utils import extract, guess_type
from calibre.translations.dynamic import translate
from calibre.utils.localization import _, canonicalize_lang, get_lang, lang_as_iso639_1
from calibre.utils.resources import get_path as P

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    from lxml.etree import _Element

    from calibre.ebooks.oeb.polish.container import Container

    #: A landmark or page list entry, with the keys dest, frag, title/pagenum and type
    type NavEntry = dict[str, str | None]
    #: The name and parsed root of a previously existing nav document
    type PreviousNav = tuple[str, _Element]
    #: A read-only NavEntry, as accepted by functions that create nav entries
    type NavEntryIn = Mapping[str, str | None]

ns = etree.FunctionNamespace('calibre_xpath_extensions')
ns.prefix = 'calibre_xpath'
ns['lower-case'] = lambda c, x: x.lower() if hasattr(x, 'lower') else x


class TOC:
    toc_title: str | None = None
    lang: str | None = None
    uid: str | None = None
    toc_file_name: str | None = None

    def __init__(self, title: str | None = None, dest: str | None = None, frag: str | None = None) -> None:
        self.title, self.dest, self.frag = title, dest, frag
        self.dest_exists: bool | None = None
        self.dest_error: str | None = None
        if self.title:
            self.title = self.title.strip()
        self.parent: TOC | None = None
        self.children: list[TOC] = []
        self.page_list: list[NavEntry] = []

    def add(self, title: str | None, dest: str | None, frag: str | None = None) -> TOC:
        c = TOC(title, dest, frag)
        self.children.append(c)
        c.parent = self
        return c

    def remove(self, child: TOC) -> None:
        self.children.remove(child)
        child.parent = None

    def remove_from_parent(self) -> None:
        if self.parent is None:
            return
        idx = self.parent.children.index(self)
        for child in reversed(self.children):
            child.parent = self.parent
            self.parent.children.insert(idx, child)
        self.parent.children.remove(self)
        self.parent = None

    def __iter__(self) -> Iterator[TOC]:
        yield from self.children

    def __len__(self) -> int:
        return len(self.children)

    @overload
    def iterdescendants(self, level: None = None) -> Iterator[TOC]: ...
    @overload
    def iterdescendants(self, level: int) -> Iterator[tuple[int, TOC]]: ...
    def iterdescendants(self, level: int | None = None) -> Iterator[TOC] | Iterator[tuple[int, TOC]]:
        gc_level = None if level is None else level + 1
        for child in self:
            if level is None:
                yield child
            else:
                yield level, child
            yield from child.iterdescendants(level=gc_level)

    def remove_duplicates(self, only_text: bool = True) -> None:
        seen: set[object] = set()
        remove: list[TOC] = []
        for child in self:
            key = child.title if only_text else (child.title, child.dest, (child.frag or None))
            if key in seen:
                remove.append(child)
            else:
                seen.add(key)
                child.remove_duplicates()
        for child in remove:
            self.remove(child)

    @property
    def depth(self) -> int:
        """The maximum depth of the navigation tree rooted at this node."""
        try:
            return max(node.depth for node in self) + 1
        except ValueError:
            return 1

    @property
    def last_child(self) -> TOC | None:
        return self.children[-1] if self.children else None

    def get_lines(self, lvl: int = 0) -> list[str]:
        frag = ('#' + self.frag) if self.frag else ''
        ans = [('\t' * lvl) + f'TOC: {self.title} --> {self.dest}{frag}']
        for child in self:
            ans.extend(child.get_lines(lvl + 1))
        return ans

    def __str__(self) -> str:
        return '\n'.join(self.get_lines())

    def to_dict(self, node_counter: Iterator[int] | None = None) -> dict[str, object]:
        ans: dict[str, object] = {
            'title': self.title,
            'dest': self.dest,
            'frag': self.frag,
            'children': [c.to_dict(node_counter) for c in self.children],
        }
        if self.dest_exists is not None:
            ans['dest_exists'] = self.dest_exists
        if self.dest_error is not None:
            ans['dest_error'] = self.dest_error
        if node_counter is not None:
            ans['id'] = next(node_counter)
        return ans

    @property
    def as_dict(self) -> dict[str, object]:
        return self.to_dict()


def child_xpath(tag: _Element, name: str) -> list[_Element]:
    return tag.xpath(f'./*[calibre_xpath:lower-case(local-name()) = "{name}"]')


def add_from_navpoint(container: Container, navpoint: _Element, parent: TOC, ncx_name: str) -> TOC:
    dest = frag = text = None
    nl = child_xpath(navpoint, 'navlabel')
    if nl:
        nl = nl[0]
        text = ''
        for txt in child_xpath(nl, 'text'):
            text += etree.tostring(txt, method='text', encoding='unicode', with_tail=False)
    content = child_xpath(navpoint, 'content')
    if content:
        content = content[0]
        href = content.get('src', None)
        if href:
            dest = container.href_to_name(href, base=ncx_name)
            frag = urlparse(href).fragment or None
    return parent.add(text or None, dest or None, frag or None)


def process_ncx_node(container: Container, node: _Element, toc_parent: TOC, ncx_name: str) -> None:
    for navpoint in node.xpath('./*[calibre_xpath:lower-case(local-name()) = "navpoint"]'):
        child = add_from_navpoint(container, navpoint, toc_parent, ncx_name)
        if child is not None:
            process_ncx_node(container, navpoint, child, ncx_name)


def parse_ncx(container: Container, ncx_name: str) -> TOC:
    root = container.parsed(ncx_name)
    assert isinstance(root, etree._Element)
    toc_root = TOC()
    navmaps = root.xpath('//*[calibre_xpath:lower-case(local-name()) = "navmap"]')
    if navmaps:
        process_ncx_node(container, navmaps[0], toc_root, ncx_name)
    toc_root.lang = toc_root.uid = None
    for attr, val in root.attrib.items():
        if attr.endswith('lang'):
            toc_root.lang = str(val)
            break
    for uid in root.xpath('//*[calibre_xpath:lower-case(local-name()) = "meta" and @name="dtb:uid"]/@content'):
        if uid:
            toc_root.uid = str(uid)
            break
    for pl in root.xpath('//*[calibre_xpath:lower-case(local-name()) = "pagelist"]'):
        for pt in pl.xpath('descendant::*[calibre_xpath:lower-case(local-name()) = "pagetarget"]'):
            # The label is the page name, such as xii, while value is only a number, which calibre itself writes as a counter
            nl = child_xpath(pt, 'navlabel')
            texts = child_xpath(nl[0], 'text') if nl else []
            label = etree.tostring(texts[0], method='text', encoding='unicode', with_tail=False) if texts else ''
            pagenum = ' '.join(label.split()) or pt.get('value')
            if pagenum:
                href = pt.xpath('descendant::*[calibre_xpath:lower-case(local-name()) = "content"]/@src')
                if href:
                    dest = container.href_to_name(href[0], base=ncx_name)
                    frag = urlparse(href[0]).fragment or None
                    toc_root.page_list.append({'dest': dest, 'pagenum': pagenum, 'frag': frag})
    return toc_root


#: Values of the class attribute of an NCX navList that correspond to EPUB 3 nav types
NAV_LIST_TYPES = frozenset(('loi', 'lot', 'loa', 'lov'))


class NavList(NamedTuple):
    title: str
    #: The class of the navList, if it is a known EPUB 3 nav type
    ntype: str | None
    #: Entries with the keys dest, frag and title
    entries: list[NavEntry]


def ncx_label(node: _Element) -> str:
    nl = child_xpath(node, 'navlabel')
    texts = child_xpath(nl[0], 'text') if nl else []
    label = etree.tostring(texts[0], method='text', encoding='unicode', with_tail=False) if texts else ''
    return ' '.join(label.split())


def parse_ncx_nav_lists(container: Container, ncx_name: str) -> list[NavList]:
    """Return the supplementary navigation lists (navList), such as lists of
    illustrations, in the specified NCX"""
    root = container.parsed(ncx_name)
    assert isinstance(root, etree._Element)
    ans = []
    for nl in root.xpath('//*[calibre_xpath:lower-case(local-name()) = "navlist"]'):
        entries: list[NavEntry] = []
        for nt in child_xpath(nl, 'navtarget'):
            href = nt.xpath('descendant::*[calibre_xpath:lower-case(local-name()) = "content"]/@src')
            if href:
                entries.append({
                    'dest': container.href_to_name(href[0], base=ncx_name),
                    'frag': urlparse(href[0]).fragment or None,
                    'title': ncx_label(nt),
                })
        if entries:
            ntype = (nl.get('class') or '').strip().lower()
            ans.append(NavList(ncx_label(nl), ntype if ntype in NAV_LIST_TYPES else None, entries))
    return ans


def add_nav_lists(container: Container, nav_lists: Iterable[NavList]) -> None:
    """Add the specified navigation lists to the nav document as extra <nav> elements"""
    tocname = find_existing_nav_toc(container)
    if tocname is None:
        return
    root = container.parsed(tocname)
    assert isinstance(root, etree._Element)
    body = first_child(root, XHTML('body'))
    if body is None:
        return
    for nav_list in nav_lists:
        entries = [e for e in nav_list.entries if e['dest'] is not None and container.has_name(e['dest']) and container.mime_map[e['dest']] in OEB_DOCS]
        if not entries:
            continue
        nav = body.makeelement(XHTML('nav'))
        body.append(nav)
        if nav_list.ntype:
            nav.set(f'{{{EPUB_NS}}}type', nav_list.ntype)
        if nav_list.title:
            h = nav.makeelement(XHTML('h1'))
            h.text = nav_list.title
            nav.append(h)
        ol = nav.makeelement(XHTML('ol'))
        nav.append(ol)
        for entry in entries:
            a = create_nav_li(container, ol, entry, tocname)
            a.text = entry['title'] or None
        pretty_xml_tree(nav)
        collapse_li(nav)
        nav.tail = '\n'
    container.dirty(tocname)


def add_from_li(container: Container, li: _Element, parent: TOC, nav_name: str) -> TOC:
    dest = frag = text = None
    for x in li.iterchildren(XHTML('a'), XHTML('span')):
        text = etree.tostring(x, method='text', encoding='unicode', with_tail=False).strip() or ' '.join(x.xpath('descendant-or-self::*/@title')).strip()
        href = x.get('href')
        if href:
            dest = nav_name if href.startswith('#') else container.href_to_name(href, base=nav_name)
            frag = urlparse(href).fragment or None
        break
    return parent.add(text or None, dest or None, frag or None)


def first_child(parent: _Element, tagname: str) -> _Element | None:
    try:
        return next(parent.iterchildren(tagname))
    except StopIteration:
        return None


def process_nav_node(container: Container, node: _Element, toc_parent: TOC, nav_name: str) -> None:
    for li in node.iterchildren(XHTML('li')):
        child = add_from_li(container, li, toc_parent, nav_name)
        ol = first_child(li, XHTML('ol'))
        if child is not None and ol is not None:
            process_nav_node(container, ol, child, nav_name)


def nav_type(nav: _Element) -> str:
    # epub:type can include other semantics. Match whole tokens and never
    # regenerate a single nav as two different navigation aids.
    raw = nav.get(f'{{{EPUB_NS}}}type') or ''
    tokens = raw.split()
    for kind in ('toc', 'page-list', 'landmarks'):
        if kind in tokens:
            return kind
    return raw


def navs_of_type(root: _Element, ntype: str) -> list[_Element]:
    """The <nav> elements whose type is exactly ntype. If there are none, the
    first one that has ntype among its other types. Navs that merely share a
    token with the one in use are separate lists that must be left alone."""
    navs = [n for n in root.iterdescendants(XHTML('nav')) if nav_type(n) == ntype]
    exact = [n for n in navs if (n.get(f'{{{EPUB_NS}}}type') or '').strip() == ntype]
    return exact or navs[:1]


def parse_nav(container: Container, nav_name: str) -> TOC:
    root = container.parsed(nav_name)
    assert isinstance(root, etree._Element)
    toc_root = TOC()
    toc_root.lang = toc_root.uid = None
    for nav in navs_of_type(root, 'toc'):
        ol = first_child(nav, XHTML('ol'))
        if ol is not None:
            process_nav_node(container, ol, toc_root, nav_name)
            for h in nav.iterchildren(*map(XHTML, 'h1 h2 h3 h4 h5 h6'.split())):
                text = etree.tostring(h, method='text', encoding='unicode', with_tail=False) or h.get('title')
                if text:
                    toc_root.toc_title = text
                    break
            break
    for nav in navs_of_type(root, 'page-list'):
        ol = first_child(nav, XHTML('ol'))
        if ol is not None:
            for li in ol.iterchildren(XHTML('li')):
                for a in li.iterchildren(XHTML('a')):
                    href = a.get('href')
                    if href:
                        text = (etree.tostring(a, method='text', encoding='unicode', with_tail=False) or a.get('title') or '').strip()
                        if text:
                            dest = nav_name if href.startswith('#') else container.href_to_name(href, base=nav_name)
                            frag = urlparse(href).fragment or None
                            toc_root.page_list.append({'dest': dest, 'pagenum': text, 'frag': frag})
            break
    return toc_root


def verify_toc_destinations(container: Container, toc: TOC) -> None:
    anchor_map: dict[str, frozenset[str]] = {}
    # Not a union as libxml2 can take quadratic time to sort its results
    id_xpath, name_xpath = XPath('/descendant::*/@id'), XPath('/descendant::h:a/@name')
    for item in toc.iterdescendants():
        name = item.dest
        if not name:
            item.dest_exists = False
            item.dest_error = _('No file named %s exists') % name
            continue
        try:
            root = container.parsed(name)
        except KeyError:
            item.dest_exists = False
            item.dest_error = _('No file named %s exists') % name
            continue
        if not isinstance(root, etree._Element):
            item.dest_exists = False
            item.dest_error = _('No HTML file named %s exists') % name
            continue
        if not item.frag:
            item.dest_exists = True
            continue
        if name not in anchor_map:
            anchor_map[name] = frozenset(id_xpath(root)).union(name_xpath(root))
        # As in check_link_destination(), try the literal id before decoding
        item.dest_exists = item.frag in anchor_map[name] or unquote(item.frag) in anchor_map[name]
        if not item.dest_exists:
            item.dest_error = _('The anchor %(a)s does not exist in file %(f)s') % dict(a=item.frag, f=name)


def find_existing_ncx_toc(container: Container) -> str | None:
    # use xpath() directly as this is an attribute query, which returns strings not elements
    toc = container.opf.xpath('//opf:spine/@toc', namespaces=OPF_NAMESPACES)
    if toc:
        toc = container.manifest_id_map.get(toc[0], None)
    if not toc:
        ncx = guess_type('a.ncx')
        toc = container.manifest_type_map.get(ncx, [None])[0]
    return toc or None


def find_existing_nav_toc(container: Container) -> str | None:
    for name in container.manifest_items_with_property('nav'):
        return name


def mark_as_nav(container: Container, name: str) -> None:
    if container.opf_version_parsed.major > 2:
        container.apply_unique_properties(name, 'nav')


def get_x_toc(
    container: Container,
    find_toc: Callable[[Container], str | None],
    parse_toc: Callable[[Container, str], TOC],
    verify_destinations: bool = True,
) -> TOC:
    def empty_toc() -> TOC:
        ans = TOC()
        ans.lang = ans.uid = None
        return ans

    toc = find_toc(container)
    ans = empty_toc() if toc is None or not container.has_name(toc) else parse_toc(container, toc)
    ans.toc_file_name = toc if toc and container.has_name(toc) else None
    if verify_destinations:
        verify_toc_destinations(container, ans)
    return ans


def get_toc(container: Container, verify_destinations: bool = True) -> TOC:
    ver = container.opf_version_parsed
    if ver.major < 3:
        return get_x_toc(container, find_existing_ncx_toc, parse_ncx, verify_destinations=verify_destinations)
    else:
        ans = get_x_toc(container, find_existing_nav_toc, parse_nav, verify_destinations=verify_destinations)
        if len(ans) == 0:
            ans = get_x_toc(container, find_existing_ncx_toc, parse_ncx, verify_destinations=verify_destinations)
        return ans


def get_guide_landmarks(container: Container) -> Iterator[NavEntry]:
    for ref in container.opf_xpath('./opf:guide/opf:reference'):
        href, title, rtype = ref.get('href'), ref.get('title'), ref.get('type')
        if not href:
            continue
        href, frag = href.partition('#')[::2]
        name = container.href_to_name(href, container.opf_name)
        if container.has_name(name):
            yield {'dest': name, 'frag': frag, 'title': title or '', 'type': rtype or ''}


def get_nav_landmarks(container: Container) -> Iterator[NavEntry]:
    nav = find_existing_nav_toc(container)
    if nav and container.has_name(nav):
        root = container.parsed(nav)
        assert isinstance(root, etree._Element)
        et = f'{{{EPUB_NS}}}type'
        for elem in navs_of_type(root, 'landmarks'):
            for li in elem.iterdescendants(XHTML('li')):
                for a in li.iterdescendants(XHTML('a')):
                    href, rtype = a.get('href'), a.get(et)
                    if href:
                        title = etree.tostring(a, method='text', encoding='unicode', with_tail=False).strip()
                        href, frag = href.partition('#')[::2]
                        name = container.href_to_name(href, nav) if href else nav
                        if container.has_name(name):
                            yield {'dest': name, 'frag': frag, 'title': title or '', 'type': rtype or ''}
                        break


def get_landmarks(container: Container) -> list[NavEntry]:
    ver = container.opf_version_parsed
    if ver.major < 3:
        return list(get_guide_landmarks(container))
    ans = list(get_nav_landmarks(container))
    if len(ans) == 0:
        ans = list(get_guide_landmarks(container))
    return ans


def ensure_id(elem: _Element, all_ids: set[str]) -> tuple[bool, str | None]:
    elem_id = elem.get('id')
    if elem_id:
        return False, elem_id
    if elem.tag == XHTML('a'):
        anchor = elem.get('name', None)
        if anchor:
            elem.set('id', anchor)
            return False, anchor
    c = 0
    while True:
        c += 1
        q = f'toc_{c}'
        if q not in all_ids:
            elem.set('id', q)
            all_ids.add(q)
            break
    return True, elem.get('id')


def elem_to_toc_text(elem: _Element, prefer_title: bool = False) -> str:
    text = xml2text(elem).strip()
    if prefer_title:
        text = elem.get('title', '').strip() or text
    if not text:
        text = elem.get('title', '')
    if not text:
        text = elem.get('alt', '')
    text = re.sub(r'\s+', ' ', text.strip())
    text = text[:1000].strip()
    if not text:
        text = _('(Untitled)')
    return text


def item_at_top(elem: _Element) -> bool:
    try:
        body = XPath('//h:body')(elem.getroottree().getroot())[0]
    except TypeError, IndexError, KeyError, AttributeError:
        return False
    ancestors = set(elem.iterancestors())
    for el in body.iterdescendants(etree.Element):
        if el is elem:
            return True
        try:
            if el.tag.endswith('}img') or (el.text and el.text.strip()):
                return False
        except Exception:
            return False
        if el not in ancestors and el.tail and el.tail.strip():
            # Only check tail of non-parent elements
            return False
    return True


def from_xpaths(container: Container, xpaths: Iterable[str], prefer_title: bool = False) -> TOC:
    """
    Generate a Table of Contents from a list of XPath expressions. Each
    expression in the list corresponds to a level of the generate ToC. For
    example: :code:`['//h:h1', '//h:h2', '//h:h3']` will generate a three level
    Table of Contents from the ``<h1>``, ``<h2>`` and ``<h3>`` tags.
    """
    tocroot = TOC()
    compiled_xpaths = [XPath(xp) for xp in xpaths]

    # Find those levels that have no elements in all spine items
    maps: OrderedDict[str, dict[int, frozenset[_Element]]] = OrderedDict()
    empty_levels = {i + 1 for i, xp in enumerate(compiled_xpaths)}
    for spinepath in container.spine_items:
        name = container.abspath_to_name(spinepath)
        root = container.parsed(name)
        assert isinstance(root, etree._Element)
        level_item_map = maps[name] = {i + 1: frozenset(xp(root)) for i, xp in enumerate(compiled_xpaths)}
        for lvl, elems in level_item_map.items():
            if elems:
                empty_levels.discard(lvl)
    # Remove empty levels from all level_maps
    if empty_levels:
        for name, lmap in tuple(maps.items()):
            lmap = {lvl: items for lvl, items in lmap.items() if lvl not in empty_levels}
            sorted_lmap = sorted(lmap.items(), key=itemgetter(0))
            lmap = {i + 1: items for i, (l, items) in enumerate(sorted_lmap)}
            maps[name] = lmap

    node_level_map = {tocroot: 0}

    def parent_for_level(child_level: int) -> TOC:
        limit = child_level - 1

        def process_node(node: TOC) -> TOC:
            child = node.last_child
            if child is None:
                return node
            lvl = node_level_map[child]
            return node if lvl > limit else child if lvl == limit else process_node(child)

        return process_node(tocroot)

    for name, level_item_map in maps.items():
        root = container.parsed(name)
        assert isinstance(root, etree._Element)
        item_level_map = {e: i for i, elems in level_item_map.items() for e in elems}
        item_dirtied = False
        all_ids = set(root.xpath('//*/@id'))

        for item in root.iterdescendants(etree.Element):
            lvl = item_level_map.get(item)
            if lvl is None:
                continue
            text = elem_to_toc_text(item, prefer_title)
            parent = parent_for_level(lvl)
            if item_at_top(item):
                dirtied, elem_id = False, None
            else:
                dirtied, elem_id = ensure_id(item, all_ids)
            item_dirtied = dirtied or item_dirtied
            toc = parent.add(text, name, elem_id)
            node_level_map[toc] = lvl
            toc.dest_exists = True

        if item_dirtied:
            container.commit_item(name, keep_parsed=True)

    return tocroot


def from_links(container: Container) -> TOC:
    """
    Generate a Table of Contents from links in the book.
    """
    candidates = TOC()
    link_path = XPath('//h:a[@href]')
    for name, is_linear in container.spine_names:
        root = container.parsed(name)
        assert isinstance(root, etree._Element)
        for a in link_path(root):
            href = a.get('href')
            if not href or not href.strip():
                continue
            frag: str | None = None
            if href.startswith('#'):
                dest = name
                frag = href[1:]
            else:
                href, _, frag = href.partition('#')
                dest = container.href_to_name(href, base=name)
            candidates.add(elem_to_toc_text(a), dest, frag=frag or None)
    verify_toc_destinations(container, candidates)
    # Only links that are accepted count when checking for duplicate titles
    # and destinations, so that a broken or duplicate link does not cause a
    # later valid link to be discarded
    toc = TOC()
    seen_titles: set[str | None] = set()
    seen_dests: set[tuple[str | None, str | None]] = set()
    for child in candidates:
        if not child.dest_exists or (child.dest, child.frag) in seen_dests or child.title in seen_titles:
            continue
        seen_dests.add((child.dest, child.frag))
        seen_titles.add(child.title)
        toc.add(child.title, child.dest, frag=child.frag).dest_exists = True
    return toc


# Tags whose contents are not displayed as text
_invisible_tags = frozenset({'script', 'style', 'noscript', 'template', 'head', 'title', 'meta', 'link'})
# Tags that group blocks, whose first block should be used instead of all their text
_container_tags = frozenset({'div', 'section', 'article', 'header', 'footer', 'main', 'aside', 'nav', 'figure', 'blockquote', 'hgroup'})


def has_direct_text(node: _Element) -> bool:
    return bool((node.text or '').strip()) or any((child.tail or '').strip() for child in node)


def find_text(node: _Element) -> str | None:
    LIMIT = 200
    pat = re.compile(r'\s+')
    for child in node:
        # Comments and processing instructions are also instances of _Element, but their tag is not a string
        if isinstance(child, etree._Element) and isinstance(child.tag, str):
            tag = barename(child.tag).lower()
            if tag in _invisible_tags:
                continue
            if tag in _container_tags and not has_direct_text(child):
                if text := find_text(child):
                    return text
                continue
            text = xml2text(child).strip()
            text = pat.sub(' ', text)
            if len(text) < 1:
                continue
            if len(text) > LIMIT:
                # Look for less text in a child of this node, recursively
                ntext = find_text(child)
                return ntext or (text[:LIMIT] + '...')
            else:
                return text


def from_files(container: Container) -> TOC:
    """
    Generate a Table of Contents from files in the book.
    """
    toc = TOC()
    for i, spinepath in enumerate(container.spine_items):
        name = container.abspath_to_name(spinepath)
        root = container.parsed(name)
        assert isinstance(root, etree._Element)
        body = XPath('//h:body')(root)
        if not body:
            continue
        text = find_text(body[0])
        if not text:
            text = name.rpartition('/')[-1]
            if i == 0 and text.rpartition('.')[0].lower() in {'titlepage', 'cover'}:
                text = _('Cover')
        toc.add(text, name)
    return toc


def node_from_loc(root: _Element, locs: Sequence[int], totals: Sequence[int] | None = None) -> _Element:
    node = root.xpath('//*[local-name()="body"]')[0]
    for i, loc in enumerate(locs):
        children = tuple(node.iterchildren(etree.Element))
        if totals is not None and totals[i] != len(children):
            raise MalformedMarkup()
        node = children[loc]
    return node


def add_id(container: Container, name: str, loc: Sequence[int], totals: Sequence[int] | None = None) -> str | None:
    root = container.parsed(name)
    assert isinstance(root, etree._Element)
    try:
        node = node_from_loc(root, loc, totals=totals)
    except MalformedMarkup:
        # The webkit HTML parser and the container parser have yielded
        # different node counts, this can happen if the file is valid XML
        # but contains constructs like nested <p> tags. So force parse it
        # with the HTML 5 parser and try again.
        raw = container.raw_data(name)
        root = container.parse_xhtml(raw, fname=name, force_html5_parse=True)
        try:
            node = node_from_loc(root, loc, totals=totals)
        except MalformedMarkup:
            raise MalformedMarkup(_('The file %s has malformed markup. Try running the Fix HTML tool before editing.') % name)
        container.replace(name, root)

    if not node.get('id'):
        ensure_id(node, set(root.xpath('//*/@id')))
    container.commit_item(name, keep_parsed=True)
    return node.get('id')


def create_ncx(toc: TOC, to_href: Callable[[str], str], btitle: str | None, lang: str, uid: str) -> _Element:
    lang = lang.replace('_', '-')
    ncx = etree.Element(NCX('ncx'), attrib={'version': '2005-1', XML('lang'): lang}, nsmap={None: NCX_NS})
    head = etree.SubElement(ncx, NCX('head'))
    etree.SubElement(head, NCX('meta'), name='dtb:uid', content=str(uid))
    etree.SubElement(head, NCX('meta'), name='dtb:depth', content=str(toc.depth))
    generator = f'calibre ({__version__})'
    etree.SubElement(head, NCX('meta'), name='dtb:generator', content=generator)
    etree.SubElement(head, NCX('meta'), name='dtb:totalPageCount', content='0')
    etree.SubElement(head, NCX('meta'), name='dtb:maxPageNumber', content='0')
    title = etree.SubElement(ncx, NCX('docTitle'))
    text = etree.SubElement(title, NCX('text'))
    text.text = btitle
    navmap = etree.SubElement(ncx, NCX('navMap'))
    spat = re.compile(r'\s+')

    play_order: Counter[str] = Counter()

    def process_node(xml_parent: _Element, toc_parent: TOC) -> None:
        for child in toc_parent:
            play_order['c'] += 1
            point = etree.SubElement(xml_parent, NCX('navPoint'), id=f"num_{play_order['c']}", playOrder=str(play_order['c']))
            label = etree.SubElement(point, NCX('navLabel'))
            title = child.title
            if title:
                title = spat.sub(' ', title)
            etree.SubElement(label, NCX('text')).text = title
            if child.dest:
                href = to_href(child.dest)
                if child.frag:
                    href += '#' + child.frag
                etree.SubElement(point, NCX('content'), src=href)
            process_node(point, child)

    process_node(navmap, toc)
    return ncx


def commit_ncx_toc(container: Container, toc: TOC, lang: str | None = None, uid: str | None = None) -> None:
    tocname = find_existing_ncx_toc(container)
    if tocname is None:
        item = container.generate_item('toc.ncx', id_prefix='toc')
        # the href was created from a valid name so it always maps back to a name
        tocname = cast('str', container.href_to_name(item.get('href'), base=container.opf_name))
        ncx_id = item.get('id')
        assert ncx_id is not None  # generate_item() always sets an id
        [s.set('toc', ncx_id) for s in container.opf_xpath('//opf:spine')]
    if not lang:
        lang = get_lang()
        for l in container.opf_xpath('//dc:language'):
            l = canonicalize_lang(xml2text(l).strip())
            if l:
                lang = l
                lang = lang_as_iso639_1(l) or l
                break
    lang = lang_as_iso639_1(lang) or lang
    if not uid:
        uid = uuid_id()
        eid = container.opf.get('unique-identifier', None)
        if eid:
            m = container.opf_xpath(f'//*[@id="{eid}"]')
            if m:
                uid = xml2text(m[0])

    title = _('Table of Contents')
    m = container.opf_xpath('//dc:title')
    if m:
        x = xml2text(m[0]).strip()
        title = x or title

    to_href = partial(container.name_to_href, base=tocname)
    root = create_ncx(toc, to_href, title, lang, uid)
    container.replace(tocname, root)
    container.pretty_print.add(tocname)


def ensure_single_nav_of_type(root: _Element, ntype: str = 'toc') -> _Element:
    navs = navs_of_type(root, ntype)
    for x in navs[1:]:
        extract(x)
    if navs:
        nav = navs[0]
        # The ToC supplies its own heading. Keep the book's heading on other lists.
        heading = nav_heading(root, ntype) if ntype != 'toc' else None
        tail = nav.tail
        attrib = dict(nav.attrib)
        nav.clear()
        nav.attrib.update(attrib)
        nav.tail = tail
        if heading is not None:
            nav.append(heading)
    else:
        nav = root.makeelement(XHTML('nav'))
        # parsed HTML documents always have a <body>
        cast('_Element', first_child(root, XHTML('body'))).append(nav)
        nav.set(f'{{{EPUB_NS}}}type', ntype)
    return nav


def set_nav_role(nav: _Element) -> None:
    # Screen readers use the role rather than the epub:type. A role set by the
    # author is kept, unless it removes the semantics of the nav, as calibre
    # has just generated its contents.
    if (nav.get('role') or '').strip() in ('', 'none', 'presentation') and (role := role_for(nav)):
        nav.set('role', role)


NAV_HEADINGS = frozenset(XHTML(f'h{i}') for i in range(1, 7))


def nav_tag_key(tag: str) -> str:
    # The nav heading may be re-generated with a different level
    return XHTML('h1') if tag in NAV_HEADINGS else tag


class SavedNavId(NamedTuple):
    eid: str
    tag: str
    dest: tuple[str, str] | None
    text: str


def nav_link_of(elem: _Element) -> _Element | None:
    if elem.tag in (XHTML('a'), XHTML('span')):
        return elem
    if elem.tag == XHTML('li'):
        for child in elem.iterchildren(XHTML('a'), XHTML('span')):
            return child


def nav_link_key(container: Container, tocname: str, link: _Element | None) -> tuple[tuple[str, str] | None, str]:
    if link is None:
        return None, ''
    dest = None
    href = link.get('href')
    if href:
        name = container.href_to_name(href, tocname)
        dest = (name or href.partition('#')[0]), href.partition('#')[2]
    return dest, re.sub(r'\s+', ' ', xml2text(link)).strip()


def save_nav_ids(container: Container, root: _Element, tocname: str, ntype: str) -> list[SavedNavId]:
    # The nav of the specified type is about to be re-generated, remember the
    # ids inside it so that they can be restored, as other parts of the book
    # may link to them, see https://bugs.launchpad.net/bugs/2169441
    ans: list[SavedNavId] = []
    for nav in navs_of_type(root, ntype):
        for elem in nav.iterdescendants(etree.Element):
            if eid := elem.get('id'):
                dest, text = nav_link_key(container, tocname, nav_link_of(elem))
                tag = elem.tag
                assert isinstance(tag, str)  # iterdescendants(Element) yields only elements
                ans.append(SavedNavId(eid, tag, dest, text))
    return ans


def nav_heading(root: _Element, ntype: str) -> _Element | None:
    for nav in navs_of_type(root, ntype)[:1]:
        for h in nav.iterchildren(*NAV_HEADINGS):
            if xml2text(h).strip():
                ans = deepcopy(h)
                ans.tail = None
                return ans


def restore_nav_ids(container: Container, root: _Element, tocname: str, nav: _Element, saved_ids: list[SavedNavId]) -> None:
    if not saved_ids:
        return
    existing_ids = {x.get('id') for x in root.xpath('//*[@id]')}
    candidates: dict[str, list[_Element]] = {}
    for elem in nav.iterdescendants(etree.Element):
        if elem.get('id') is None:
            tag = elem.tag
            assert isinstance(tag, str)  # iterdescendants(Element) yields only elements
            candidates.setdefault(nav_tag_key(tag), []).append(elem)
    keys: dict[_Element, tuple[tuple[str, str] | None, str]] = {}

    def key_for(elem: _Element) -> tuple[tuple[str, str] | None, str]:
        if elem not in keys:
            keys[elem] = nav_link_key(container, tocname, nav_link_of(elem))
        return keys[elem]

    def find_target(s: SavedNavId) -> _Element | None:
        elems = [e for e in candidates.get(nav_tag_key(s.tag), ()) if e.get('id') is None]
        if s.tag not in (XHTML('a'), XHTML('span'), XHTML('li')):
            return elems[0] if elems else None
        # Match on the full destination, then only on the file (conversion
        # can remove fragments pointing to the top of a file) and finally on
        # the text of the entry.
        matchers: list[Callable[[tuple[str, str] | None, str], bool]] = []
        if (sdest := s.dest) is not None:
            matchers.append(lambda d, t: d == sdest)
            matchers.append(lambda d, t: d is not None and d[0] == sdest[0])
        if s.text:
            matchers.append(lambda d, t: t == s.text)
        for matches in matchers:
            for e in elems:
                if matches(*key_for(e)):
                    return e

    unmatched: list[str] = []
    for s in saved_ids:
        if s.eid in existing_ids:
            continue
        target = find_target(s)
        if target is None:
            unmatched.append(s.eid)
        else:
            target.set('id', s.eid)
        existing_ids.add(s.eid)
    # Ids for which no corresponding entry exists are preserved as empty
    # anchors just before the nav so that links to them remain valid. They
    # cannot go inside the nav as its content model allows only a heading
    # followed by a single <ol>, see https://bugs.launchpad.net/bugs/2170400
    for eid in unmatched:
        span = nav.makeelement(XHTML('span'))
        span.set('id', eid)
        span.tail = '\n'
        nav.addprevious(span)


def ensure_container_has_nav(container: Container, lang: str | None = None, previous_nav: PreviousNav | None = None) -> tuple[str, _Element]:
    tocname = find_existing_nav_toc(container)
    nav_name = None
    if previous_nav is not None:
        nav_name = container.href_to_name(previous_nav[0])
        if nav_name and container.exists(nav_name):
            tocname = nav_name
            container.apply_unique_properties(tocname, 'nav')
    if tocname is None:
        item = container.generate_item(nav_name or 'nav.xhtml', id_prefix='nav')
        item.set('properties', 'nav')
        # the href was created from a valid name so it always maps back to a name
        tocname = cast('str', container.href_to_name(item.get('href'), base=container.opf_name))
        if previous_nav is not None:
            root = previous_nav[1]
        else:
            root = container.parse_xhtml(P('templates/new_nav.html', data=True).decode('utf-8'))
        container.replace(tocname, root)
    else:
        root = container.parsed(tocname)
        assert isinstance(root, etree._Element)
    if lang:
        lang = lang_as_iso639_1(lang) or lang
        root.set('lang', lang)
        root.set(f'{{{XML_NS}}}lang', lang)
    return tocname, root


def collapse_li(parent: _Element) -> None:
    for li in parent.iterdescendants(XHTML('li')):
        if len(li) == 1:
            li.text = None
            li[0].tail = None


def create_nav_li(container: Container, ol: _Element, entry: NavEntryIn, tocname: str) -> _Element:
    li = ol.makeelement(XHTML('li'))
    ol.append(li)
    a = li.makeelement(XHTML('a'))
    li.append(a)
    # callers only pass entries whose dest is a name in the container
    href = container.name_to_href(cast('str', entry['dest']), tocname)
    if entry['frag']:
        href += '#' + entry['frag']
    a.set('href', href)
    return a


def set_landmarks(container: Container, root: _Element, tocname: str, landmarks: Iterable[NavEntryIn]) -> None:
    saved_ids = save_nav_ids(container, root, tocname, 'landmarks')
    nav = ensure_single_nav_of_type(root, 'landmarks')
    nav.set('hidden', '')
    ol = nav.makeelement(XHTML('ol'))
    nav.append(ol)
    for entry in landmarks:
        dest, etype = entry['dest'], entry['type']
        if etype and dest is not None and container.has_name(dest) and container.mime_map[dest] in OEB_DOCS:
            a = create_nav_li(container, ol, entry, tocname)
            a.set(f'{{{EPUB_NS}}}type', etype)
            a.text = entry['title'] or None
    if not len(ol):
        # An empty list is invalid and the landmarks nav is optional
        extract(nav)
        return
    restore_nav_ids(container, root, tocname, nav, saved_ids)
    pretty_xml_tree(nav)
    collapse_li(nav)


def commit_nav_toc(
    container: Container, toc: TOC, lang: str | None = None, landmarks: Iterable[NavEntryIn] | None = None, previous_nav: PreviousNav | None = None
) -> None:
    tocname, root = ensure_container_has_nav(container, lang=lang, previous_nav=previous_nav)
    saved_ids = save_nav_ids(container, root, tocname, 'toc')
    saved_page_list_ids = save_nav_ids(container, root, tocname, 'page-list')
    # The ToC created by conversion has no title, so keep the heading from the
    # nav of the input book
    previous_heading = None if previous_nav is None or toc.toc_title else nav_heading(root, 'toc')
    nav = ensure_single_nav_of_type(root, 'toc')
    set_nav_role(nav)
    if previous_heading is not None:
        nav.append(previous_heading)
    elif toc.toc_title:
        nav.append(nav.makeelement(XHTML('h1')))
        nav[-1].text = toc.toc_title

    rnode = nav.makeelement(XHTML('ol'))
    nav.append(rnode)
    to_href = partial(container.name_to_href, base=tocname)
    spat = re.compile(r'\s+')

    def process_node(xml_parent: _Element, toc_parent: TOC) -> None:
        for child in toc_parent:
            li = xml_parent.makeelement(XHTML('li'))
            xml_parent.append(li)
            title = child.title or ''
            title = spat.sub(' ', title).strip()
            a = li.makeelement(XHTML('a' if child.dest else 'span'))
            a.text = title
            li.append(a)
            if child.dest:
                href = to_href(child.dest)
                if child.frag:
                    href += '#' + child.frag
                a.set('href', href)
            if len(child):
                ol = li.makeelement(XHTML('ol'))
                li.append(ol)
                process_node(ol, child)

    process_node(rnode, toc)
    restore_nav_ids(container, root, tocname, nav, saved_ids)
    pretty_xml_tree(nav)

    collapse_li(nav)
    nav.tail = '\n'

    if landmarks is not None:
        set_landmarks(container, root, tocname, landmarks)

    if toc.page_list:
        nav = ensure_single_nav_of_type(root, 'page-list')
        set_nav_role(nav)
        nav.set('hidden', '')
        ol = nav.makeelement(XHTML('ol'))
        nav.append(ol)
        for entry in toc.page_list:
            dest = entry['dest']
            if dest is not None and container.has_name(dest) and container.mime_map[dest] in OEB_DOCS:
                a = create_nav_li(container, ol, entry, tocname)
                a.text = str(entry['pagenum'])
        if len(ol):
            restore_nav_ids(container, root, tocname, nav, saved_page_list_ids)
            pretty_xml_tree(nav)
            collapse_li(nav)
        else:
            # An empty list is invalid and the page-list nav is optional
            extract(nav)
    container.replace(tocname, root)


def commit_toc(container: Container, toc: TOC, lang: str | None = None, uid: str | None = None) -> None:
    commit_ncx_toc(container, toc, lang=lang, uid=uid)
    if container.opf_version_parsed.major > 2:
        commit_nav_toc(container, toc, lang=lang)


def remove_names_from_toc(container: Container, names: Iterable[str]) -> list[str | None]:
    changed: list[str | None] = []
    names = frozenset(names)
    for find_toc, parse_toc, commit_toc in (
        (find_existing_ncx_toc, parse_ncx, commit_ncx_toc),
        (find_existing_nav_toc, parse_nav, commit_nav_toc),
    ):
        toc = get_x_toc(container, find_toc, parse_toc, verify_destinations=False)
        if len(toc) > 0:
            remove: list[TOC] = []
            for node in toc.iterdescendants():
                if node.dest in names:
                    remove.append(node)
            if remove:
                for node in reversed(remove):
                    node.remove_from_parent()
                commit_toc(container, toc)
                changed.append(find_toc(container))
    return changed


def find_inline_toc(container: Container) -> str | None:
    for name, linear in container.spine_names:
        root = container.parsed(name)
        assert isinstance(root, etree._Element)
        if root.xpath('//*[local-name()="body" and @id="calibre_generated_inline_toc"]'):
            return name


def toc_to_html(toc: TOC, container: Container, toc_name: str | None, title: str, lang: str | None = None) -> _Element:

    def process_node(html_parent: _Element, toc: TOC, level: int = 1, indent: str = '  ', style_level: int = 2) -> None:
        li = html_parent.makeelement(XHTML('li'))
        li.tail = '\n' + (indent * level)
        html_parent.append(li)
        name, frag = toc.dest, toc.frag
        href = '#'
        if name:
            href = container.name_to_href(name, toc_name)
            if frag:
                href += '#' + frag
        a = li.makeelement(XHTML('a'), href=href)
        a.text = toc.title
        li.append(a)
        if len(toc) > 0:
            parent = li.makeelement(XHTML('ul'))
            parent.set('class', f'level{style_level}')
            li.append(parent)
            a.tail = '\n\n' + (indent * (level + 2))
            parent.text = '\n' + (indent * (level + 3))
            parent.tail = '\n\n' + (indent * (level + 1))
            for child in toc:
                process_node(parent, child, level + 3, style_level=style_level + 1)
            parent[-1].tail = '\n' + (indent * (level + 2))

    E = ElementMaker(namespace=XHTML_NS, nsmap={None: XHTML_NS})
    html = E.html(
        E.head(
            E.title(title),
            E.style(P('templates/inline_toc_styles.css', data=True).decode('utf-8'), type='text/css'),
        ),
        E.body(
            E.h2(title),
            E.ul(),
            id='calibre_generated_inline_toc',
        ),
    )

    ul = html[1][1]
    ul.set('class', 'level1')
    for child in toc:
        process_node(ul, child)
    if lang:
        html.set('lang', lang)
    pretty_html_tree(container, html)
    return html


def create_inline_toc(container: Container, title: str | None = None) -> str | None:
    """
    Create an inline (HTML) Table of Contents from the existing Table of
    Contents of the book. For EPUB 2 books, this is the NCX. For EPUB 3
    books, the navigation document is used, falling back to the NCX if the
    navigation document has no entries.

    :param title: The title for this table of contents.
    """
    lang = get_book_language(container)
    default_title = 'Table of Contents'
    if lang:
        lang = lang_as_iso639_1(lang) or lang
        default_title = translate(lang, default_title)
    title = title or default_title
    toc = get_toc(container)
    if len(toc) == 0:
        return None
    toc_name = find_inline_toc(container)

    name = toc_name
    html = toc_to_html(toc, container, name, title, lang)
    raw = serialize(html, 'text/html')
    if name is None:
        name, c = 'toc.xhtml', 0
        while container.has_name_case_insensitive(name) or container.manifest_has_name(name):
            c += 1
            name = f'toc{c}.xhtml'
        container.add_file(name, raw, spine_index=0)
    else:
        with container.open(name, 'wb') as f:
            f.write(raw)
    set_guide_item(container, 'toc', title, name, frag='calibre_generated_inline_toc')
    return name
