#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

from copy import deepcopy
from itertools import count
from typing import TYPE_CHECKING, NamedTuple

from lxml.etree import tostring

from calibre.ebooks.metadata.toc import TOC
from calibre.ebooks.oeb.polish.toc import elem_to_toc_text

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from lxml.etree import _Element
    from lxml.html import HtmlElement

    from calibre.ebooks.docx.names import DOCXNamespace
    from calibre.ebooks.docx.styles import Styles
    from calibre.utils.logging import Log


class TocItem(NamedTuple):
    text: str
    anchor: str
    indent: float


def without_ruby_text(elem: HtmlElement) -> HtmlElement:
    "A copy of elem without the ruby text, so that it does not show up in the ToC"
    ans = deepcopy(elem)
    for rt in ans.xpath('.//rt'):
        rt.drop_tree()
    return ans


def from_headings(body: HtmlElement, log: Log, namespace: DOCXNamespace, num_levels: int = 3) -> TOC | None:
    "Create a TOC from headings in the document"
    tocroot = TOC()
    all_heading_nodes = body.xpath('//*[@data-heading-level]')
    level_prev: dict[int, TOC | None] = {i + 1: None for i in range(num_levels)}
    level_prev[0] = tocroot
    level_item_map = {i: frozenset(x for x in all_heading_nodes if int(x.get('data-heading-level')) == i) for i in range(1, num_levels + 1)}
    item_level_map = {e: i for i, elems in level_item_map.items() for e in elems}

    idcount = count()

    def ensure_id(elem: HtmlElement) -> str:
        ans = elem.get('id', None)
        if not ans:
            ans = f'toc_id_{next(idcount) + 1}'
            elem.set('id', ans)
        return ans

    for item in all_heading_nodes:
        lvl = plvl = item_level_map.get(item)
        if lvl is None:
            continue
        parent = None
        assert isinstance(plvl, int)
        while parent is None:
            plvl -= 1
            parent = level_prev[plvl]
        lvl = plvl + 1
        elem_id = ensure_id(item)
        text = elem_to_toc_text(without_ruby_text(item))
        toc = parent.add_item('index.html', elem_id, text)
        level_prev[lvl] = toc
        for i in range(lvl + 1, num_levels + 1):
            level_prev[i] = None

    if len(tuple(tocroot.flat())) > 1:
        log('Generating Table of Contents from headings')
        return tocroot


def structure_toc(entries: Sequence[TocItem]) -> TOC:
    indent_vals = sorted({x.indent for x in entries})
    last_found: list[TOC | None] = [None for i in indent_vals]
    newtoc = TOC()

    if len(indent_vals) > 6:
        for x in entries:
            newtoc.add_item('index.html', x.anchor, x.text)
        return newtoc

    def find_parent(level: int) -> TOC:
        candidates = last_found[:level]
        for x in reversed(candidates):
            if x is not None:
                return x
        return newtoc

    for item in entries:
        level = indent_vals.index(item.indent)
        parent = find_parent(level)
        last_found[level] = parent.add_item('index.html', item.anchor, item.text)
        for i in range(level + 1, len(last_found)):
            last_found[i] = None

    return newtoc


def link_to_txt(a: HtmlElement, styles: Styles, object_map: Mapping[HtmlElement, _Element]) -> str:
    if len(a) > 1:
        for child in a:
            run = object_map.get(child, None)
            if run is not None:
                rs = styles.resolve(run)
                assert rs is not None  # object_map only contains w:p and w:r elements
                if rs.css.get('display', None) == 'none':
                    a.remove(child)

    return tostring(without_ruby_text(a), method='text', with_tail=False, encoding='unicode').strip()


def from_toc(
    docx: _Element,
    link_map: Mapping[_Element, HtmlElement],
    styles: Styles,
    object_map: Mapping[HtmlElement, _Element],
    log: Log,
    namespace: DOCXNamespace,
) -> TOC | None:
    XPath, get, ancestor = namespace.XPath, namespace.get, namespace.ancestor
    toc_level = None
    level = 0
    toc: list[TocItem] = []
    for tag in XPath('//*[(@w:fldCharType and name()="w:fldChar") or name()="w:hyperlink" or name()="w:instrText"]')(docx):
        n = tag.tag.rpartition('}')[-1]
        if n == 'fldChar':
            t = get(tag, 'w:fldCharType')
            if t == 'begin':
                level += 1
            elif t == 'end':
                level -= 1
                if toc_level is not None and level < toc_level:
                    break
        elif n == 'instrText':
            if level > 0 and tag.text and tag.text.strip().startswith('TOC '):
                toc_level = level
        elif n == 'hyperlink':
            if toc_level is not None and level >= toc_level and tag in link_map:
                a = link_map[tag]
                href = a.get('href', None)
                txt = link_to_txt(a, styles, object_map)
                p = ancestor(tag, 'w:p')
                if txt and href and p is not None:
                    ps = styles.resolve_paragraph(p)
                    indent = ps.margin_right if ps.bidi is True else ps.margin_left
                    try:
                        ml = float(indent[:-2])  # ty: ignore[not-subscriptable]  # TypeError is handled below
                    except TypeError, ValueError, AttributeError:
                        ml = 0
                    if ps.text_align in {'center', 'right'}:
                        ml = 0
                    toc.append(TocItem(txt, href[1:], ml))
    if toc:
        log('Found Word Table of Contents, using it to generate the Table of Contents')
        return structure_toc(toc)


def create_toc(
    docx: _Element,
    body: HtmlElement,
    link_map: Mapping[_Element, HtmlElement],
    styles: Styles,
    object_map: Mapping[HtmlElement, _Element],
    log: Log,
    namespace: DOCXNamespace,
) -> TOC | None:
    ans = from_toc(docx, link_map, styles, object_map, log, namespace) or from_headings(body, log, namespace)
    # Remove heading level attributes
    for h in body.xpath('//*[@data-heading-level]'):
        del h.attrib['data-heading-level']
    return ans
