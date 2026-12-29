#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import copy
import os
import re
from typing import TYPE_CHECKING, cast
from urllib.parse import quote, unquote, urlparse

from kgcss import RuleType
from lxml import etree

from calibre.ebooks.oeb.base import OEB_DOCS, OPF, XHTML, XPNSMAP, XPath, barename, rewrite_idrefs
from calibre.ebooks.oeb.polish.errors import MalformedMarkup
from calibre.ebooks.oeb.polish.replace import LinkRebaser
from calibre.ebooks.oeb.polish.toc import node_from_loc
from calibre.utils.localization import _
from calibre.utils.logging import DevNull

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence

    from lxml.etree import _Element, _ElementTree

    from calibre.ebooks.oeb.polish.container import Container
    from calibre.utils.logging import Log


class AbortError(ValueError):
    pass


def in_table(node: _Element | None) -> bool:
    while node is not None:
        tag = node.tag
        assert isinstance(tag, str)  # split points and their ancestors are always elements with str tags
        if tag.endswith('}table'):
            return True
        node = node.getparent()
    return False


def adjust_split_point(split_point: _Element, log: Log) -> _Element:
    '''
    Move the split point up its ancestor chain if it has no content
    before it. This handles the common case:
    <div id="chapter1"><h2>Chapter 1</h2>...</div> with a page break on the
    h2.
    '''
    sp = split_point
    while True:
        parent = sp.getparent()
        if parent is None:
            break
        parent_tag = parent.tag
        assert isinstance(parent_tag, str)  # the parent of a node is always an element
        if barename(parent_tag) in {'body', 'html'} or (parent.text and parent.text.strip()) or parent.index(sp) > 0:
            break
        sp = parent

    if sp is not split_point:
        log.debug('Adjusted split point to ancestor')

    return sp


def get_body(root: _Element) -> _Element | None:
    return root.find('h:body', namespaces=XPNSMAP)


def has_text(text: str | None) -> bool:
    # Only XML whitespace is insignificant, str.isspace() would also match
    # characters such as non-breaking spaces, which must be preserved
    return bool(text and text.strip(' \t\r\n'))


def do_split(split_point: _Element, log: Log, before: bool = True) -> tuple[_ElementTree, _ElementTree]:
    """
    Split tree into a *before* and an *after* tree at ``split_point``.

    :param split_point: The Element at which to split
    :param before: If True tree is split before split_point, otherwise after split_point
    :return: before_tree, after_tree
    """
    if before:
        # We cannot adjust for after since moving an after split point to a
        # parent will cause breakage if the parent contains any content
        # after the original split point
        split_point = adjust_split_point(split_point, log)
    tree = split_point.getroottree()
    path = tree.getpath(split_point)

    tree, tree2 = copy.deepcopy(tree), copy.deepcopy(tree)
    root, root2 = tree.getroot(), tree2.getroot()
    # callers only split documents that have a <body>
    body, body2 = cast('_Element', get_body(root)), cast('_Element', get_body(root2))
    split_point = root.xpath(path)[0]
    split_point2 = root2.xpath(path)[0]

    def nix_element(elem: _Element, top: bool = True) -> None:
        # Remove elem unless top is False in which case replace elem by its
        # children
        parent = cast('_Element', elem.getparent())  # descendants of <body> always have a parent
        if not top:
            # Move the children (with their tails) to before elem. Avoids
            # parent.index() and slice assignment which are both O(number of
            # children of parent), making splitting of large flat bodies
            # quadratic.
            for child in tuple(elem.iterchildren()):
                elem.addprevious(child)
        parent.remove(elem)

    # Tree 1
    hit_split_point = False
    keep_descendants = False
    split_point_descendants = frozenset(split_point.iterdescendants())
    # The text after an ancestor of the split point is also after the split
    # point, so it must only be in Tree 2
    for elem in XPath('ancestor::*[ancestor::h:body]')(split_point):
        if has_text(elem.tail):
            elem.tail = '\n'
    for elem in tuple(body.iterdescendants()):
        if elem is split_point:
            hit_split_point = True
            if before:
                nix_element(elem)
            else:
                # We want to keep the descendants of the split point in
                # Tree 1
                keep_descendants = True
                # We want the split point element, but not its tail
                elem.tail = '\n'

            continue
        if hit_split_point:
            if keep_descendants:
                if elem in split_point_descendants:
                    # elem is a descendant keep it
                    continue
                else:
                    # We are out of split_point, so prevent further set
                    # lookups of split_point_descendants
                    keep_descendants = False
            nix_element(elem)

    # Tree 2
    body2.text = '\n'
    ancestors = frozenset(XPath('ancestor::*')(split_point2))
    for elem in tuple(body2.iterdescendants()):
        if elem is split_point2:
            if not before:
                # Keep the split point element's tail, if it contains non-whitespace
                # text
                tail = elem.tail
                if has_text(tail):
                    parent = elem.getparent()
                    idx = parent.index(elem)
                    if idx == 0:
                        parent.text = (parent.text or '') + tail
                    else:
                        sib = parent[idx - 1]
                        sib.tail = (sib.tail or '') + tail
                # Remove the element itself
                nix_element(elem)
            break
        if elem in ancestors:
            # We have to preserve the ancestors as they could have CSS
            # styles that are inherited/applicable, like font or
            # width. So we only remove the text, if any.
            elem.text = '\n'
        else:
            nix_element(elem, top=False)

    return tree, tree2


def split_at_body_children(tree: _ElementTree, split_points: Sequence[tuple[_Element, bool]], log: Log) -> list[_ElementTree] | None:
    """
    Split ``tree`` at all of ``split_points`` at once. The result is identical
    to calling :func:`do_split` for every split point in turn, on the
    sub-tree containing it, but much faster when there are many split points,
    as :func:`do_split` copies the entire remaining tree for every split.

    This works only when every split point (after adjustment, for split
    points with before=True) is a direct child of <body> and the split points
    are in document order. Otherwise, None is returned and nothing is done.
    ``tree`` is not modified.

    :param split_points: Sequence of (split_point, before) pairs, where
        split_point is an element in ``tree`` and before has the same meaning
        as for :func:`do_split`
    :return: The list of trees, len(split_points) + 1 long, or None
    """
    body = get_body(tree.getroot())
    if body is None:
        return None
    positions = {child: i for i, child in enumerate(body)}
    # Adjust silently, so that nothing is logged if we end up returning None
    # and the caller falls back to do_split(), which will log it.
    quiet_log = DevNull()
    num_adjusted = 0
    cuts: list[int] = []
    after_cuts: list[int] = []
    for split_point, before in split_points:
        if before:
            adjusted = adjust_split_point(split_point, quiet_log)
            if adjusted is not split_point:
                num_adjusted += 1
                split_point = adjusted
        idx = positions.get(split_point)
        if idx is None:
            return None
        if not before:
            if has_text(split_point.tail):
                # do_split() has special handling for this case
                return None
            idx += 1
            after_cuts.append(idx)
        if cuts and idx < cuts[-1]:
            return None
        cuts.append(idx)
    for _i in range(num_adjusted):
        log.debug('Adjusted split point to ancestor')

    # Only ever copy whole trees and delete from them, moving nodes between
    # trees would cause lxml to remove redundant namespace declarations,
    # unlike do_split(). Splitting at the middle cut recursively means the
    # total cost is O(size of tree * log(number of cuts)).
    work = copy.deepcopy(tree)
    work_body = cast('_Element', get_body(work.getroot()))
    for idx in after_cuts:
        # do_split() keeps the split point in the before tree but replaces its tail
        work_body[idx - 1].tail = '\n'

    def split_range(t: _ElementTree, first_child: int, cuts: list[int]) -> list[_ElementTree]:
        # t contains the original body children from first_child onwards,
        # up to the next cut not in cuts
        if not cuts:
            return [t]
        mid = len(cuts) // 2
        cut = cuts[mid]
        head = copy.deepcopy(t)
        del cast('_Element', get_body(head.getroot()))[cut - first_child :]
        after_body = cast('_Element', get_body(t.getroot()))
        del after_body[: cut - first_child]
        after_body.text = '\n'
        return split_range(head, first_child, cuts[:mid]) + split_range(t, cut, cuts[mid + 1 :])

    return split_range(work, 0, cuts)


def split_anchor(fragment: str, anchors: Collection[str]) -> str:
    # Match the literal id first, as in check_link_destination().
    return fragment if fragment in anchors else unquote(fragment)


def has_content(elem: _Element) -> bool:
    # string() does not include the text of comments
    if has_text(cast('str', elem.xpath('string()'))):
        return True
    tags = ('img', 'svg', 'math', 'video', 'audio', 'canvas', 'object', 'embed', 'iframe')
    return bool(elem.xpath('descendant-or-self::*[{}]'.format(' or '.join(f'local-name()="{t}"' for t in tags))))


def split_anchors(root1: _Element, root2: _Element, top_name: str, bottom_name: str) -> dict[str, str]:
    """Map the anchors in the two halves of a split file to the name of the file
    that links to them should point to"""
    body = get_body(root1)
    anchors = {'': top_name}
    # Prefer ids over legacy named anchors
    for expr, attr in (('//*[@id]', 'id'), ('//*[local-name()="a" and @name]', 'name')):
        bottom = frozenset(cast('str', elem.get(attr)) for elem in root2.xpath(expr))
        for elem in root1.xpath(expr):
            anchor = cast('str', elem.get(attr))  # selected by the XPath expression
            # A container spanning the split is present in both halves. It
            # begins in the first file, unless only an empty shell of it is left
            # there. <html>, <head> and <body> always belong to the first file.
            if anchor not in bottom or body not in elem.iterancestors() or has_content(elem):
                anchors.setdefault(anchor, top_name)
        for anchor in bottom:
            anchors.setdefault(anchor, bottom_name)
    return anchors


class SplitLinkReplacer:
    replaced: bool
    file_type: str

    def __init__(
        self, base: str, bottom_anchors: Collection[str], top_name: str, bottom_name: str, container: Container, known_anchors: Collection[str] = ()
    ) -> None:
        self.bottom_anchors, self.bottom_name = bottom_anchors, bottom_name
        self.known_anchors = known_anchors or bottom_anchors
        self.container, self.top_name = container, top_name
        self.base = base
        self.replaced = False

    def __call__(self, url: str) -> str:
        if url and url.startswith('#'):
            return url
        name = self.container.href_to_name(url, self.base)
        if name != self.top_name:
            return url
        purl = urlparse(url)
        if purl.fragment and split_anchor(purl.fragment, self.known_anchors) in self.bottom_anchors:
            url = self.container.name_to_href(self.bottom_name, self.base) + '#' + purl.fragment
            self.replaced = True
        return url


def split(container: Container, name: str, loc_or_xpath: str | Sequence[int], before: bool = True, totals: Sequence[int] | None = None) -> str:
    '''
    Split the file specified by name at the position specified by loc_or_xpath.
    Splitting automatically migrates all links and references to the affected
    files.

    :param loc_or_xpath: Should be an XPath expression such as
        ``//*[@id="split_here"]``. Can also be a *loc* which is used internally to
        implement splitting in the preview panel.
    :param before: If True the split occurs before the identified element otherwise after it.
    :param totals: Used internally
    '''

    root = container.parsed(name)
    assert isinstance(root, etree._Element)
    if isinstance(loc_or_xpath, str):
        split_point = root.xpath(loc_or_xpath)[0]
    else:
        try:
            split_point = node_from_loc(root, loc_or_xpath, totals=totals)
        except MalformedMarkup:
            # The webkit HTML parser and the container parser have yielded
            # different node counts, this can happen if the file is valid XML
            # but contains constructs like nested <p> tags. So force parse it
            # with the HTML 5 parser and try again.
            raw = container.raw_data(name)
            root = container.parse_xhtml(raw, fname=name, force_html5_parse=True)
            try:
                split_point = node_from_loc(root, loc_or_xpath, totals=totals)
            except MalformedMarkup:
                raise MalformedMarkup(_('The file %s has malformed markup. Try running the Fix HTML tool before splitting') % name)
            container.replace(name, root)
    if in_table(split_point):
        raise AbortError('Cannot split inside tables')
    split_tag = split_point.tag
    assert isinstance(split_tag, str)  # split points are always elements, checked in in_table() above
    if split_tag.endswith('}body'):
        raise AbortError('Cannot split on the <body> tag')
    tree1, tree2 = do_split(split_point, container.log, before=before)
    root1, root2 = tree1.getroot(), tree2.getroot()
    base, ext = name.rpartition('.')[0::2]
    base = re.sub(r'_split\d+$', '', base)
    nname: str | None = None
    s = 0
    while not nname or container.exists(nname):
        s += 1
        nname = f'{base}_split{s}.{ext}'
    manifest_item = container.generate_item(nname, media_type=container.mime_map[name])
    # the href of a generated item always maps back to a name
    bottom_name = cast('str', container.href_to_name(manifest_item.get('href'), container.opf_name))

    anchors = split_anchors(root1, root2, name, bottom_name)

    # Fix links in the split trees
    for r in (root1, root2):
        for a in r.xpath('//*[@href]'):
            url = a.get('href')
            assert url is not None  # guaranteed by the XPath expression
            if url.startswith('#'):
                fname = name
            else:
                fname = container.href_to_name(url, name)
            if fname == name:
                purl = urlparse(url)
                target = anchors.get(split_anchor(purl.fragment, anchors))
                if target == name:
                    if r is root2:
                        a.set('href', f'{container.name_to_href(name, bottom_name)}#{purl.fragment}')
                    else:
                        a.set('href', '#' + purl.fragment)
                elif target == bottom_name:
                    if r is root1:
                        a.set('href', f'{container.name_to_href(bottom_name, name)}#{purl.fragment}')
                    else:
                        a.set('href', '#' + purl.fragment)

    # Fix all links in the container that point to anchors in the bottom tree
    anchors_in_bottom = frozenset(anchor for anchor, target in anchors.items() if target == bottom_name)
    for fname, media_type in container.mime_map.items():
        if fname not in {name, bottom_name}:
            repl = SplitLinkReplacer(fname, anchors_in_bottom, name, bottom_name, container, anchors)
            container.replace_links(fname, repl)

    container.replace(name, root1)
    container.replace(bottom_name, root2)

    spine = container.opf_xpath('//opf:spine')[0]
    for spine_item, spine_name, linear in container.spine_iter:
        if spine_name == name:
            break
    index = spine.index(spine_item) + 1

    si = spine.makeelement(OPF('itemref'), idref=cast('str', manifest_item.get('id')))  # generated items always have an id
    if not linear:
        si.set('linear', 'no')
    container.insert_into_xml(spine, si, index=index)
    container.dirty(container.opf_name)
    return bottom_name


def multisplit(container: Container, name: str, xpath: str, before: bool = True) -> list[str]:
    """
    Split the specified file at multiple locations (all tags that match the specified XPath expression). See also: :func:`split`.
    Splitting automatically migrates all links and references to the affected
    files.

    :param before: If True the splits occur before the identified element otherwise after it.
    """
    root = container.parsed(name)
    assert isinstance(root, etree._Element)
    nodes = root.xpath(xpath, namespaces=XPNSMAP)
    if not nodes:
        raise AbortError(_('The expression %s did not match any nodes') % xpath)
    for split_point in nodes:
        if in_table(split_point):
            raise AbortError('Cannot split inside tables')
        if split_point.tag.endswith('}body'):
            raise AbortError('Cannot split on the <body> tag')

    for i, tag in enumerate(nodes):
        tag.set('calibre-split-point', str(i))

    current = name
    all_names = [name]
    for i in range(len(nodes)):
        current = split(container, current, f'//*[@calibre-split-point="{i}"]', before=before)
        all_names.append(current)

    for x in all_names:
        xroot = container.parsed(x)
        assert isinstance(xroot, etree._Element)
        for tag in xroot.xpath('//*[@calibre-split-point]'):
            tag.attrib.pop('calibre-split-point')
        container.dirty(x)

    return all_names[1:]


def merged_fragment(fragment: str, anchor_map: Mapping[str, str], anchors: Collection[str]) -> str:
    # As in check_link_destination(), try the literal id before decoding.
    original = fragment if fragment in anchor_map else unquote(fragment)
    target = anchor_map.get(original)
    if target is None:
        return fragment
    # Keep the original spelling if possible. A literal id in another chapter
    # can shadow the encoded spelling of the destination.
    if target == original and (fragment == target or fragment not in anchors):
        return fragment
    # Not all code that reads links decodes fragments, so encode only if the link
    # was encoded or the id itself looks encoded.
    encoded = quote(target) if fragment != original or unquote(target) != target else target
    return target if encoded in anchors else encoded


class MergeLinkReplacer:
    replaced: bool
    file_type: str

    def __init__(self, base: str, anchor_map: Mapping[str, Mapping[str, str]], master: str, container: Container, anchors: Collection[str]) -> None:
        self.container, self.anchor_map = container, anchor_map
        self.anchors = anchors
        self.master = master
        self.base = base
        self.replaced = False

    def __call__(self, url: str) -> str:
        if url and url.startswith('#'):
            return url
        name = self.container.href_to_name(url, self.base)
        amap = self.anchor_map.get(name, None) if name is not None else None
        if amap is None:
            return url
        purl = urlparse(url)
        frag = merged_fragment(purl.fragment, amap, self.anchors)
        url = self.container.name_to_href(self.master, self.base) + '#' + frag
        self.replaced = True
        return url


def add_text(body: _Element, text: str) -> None:
    if len(body) > 0:
        body[-1].tail = (body[-1].tail or '') + text
    else:
        body.text = (body.text or '') + text


def all_anchors(root: _Element) -> set[str]:
    return set(root.xpath('//*/@id')) | set(root.xpath('//*/@name'))


def all_stylesheets(container: Container, name: str) -> Iterator[str | None]:
    root = container.parsed(name)
    assert isinstance(root, etree._Element)
    for link in XPath('//h:head/h:link[@href]')(root):
        sname = container.href_to_name(link.get('href'), name)
        typ = link.get('type', 'text/css')
        if typ == 'text/css':
            yield sname


def unique_anchor(seen_anchors: Collection[str], current: str) -> str:
    c = 0
    ans = current
    while ans in seen_anchors:
        c += 1
        ans = f'{current}_{c}'
    return ans


def remove_name_attributes(root: _Element) -> None:
    # Remove all name attributes, replacing them with id attributes
    for elem in root.xpath('//*[@id and @name]'):
        del elem.attrib['name']
    for elem in root.xpath('//*[@name]'):
        elem.set('id', elem.attrib.pop('name'))


def merge_html(container: Container, names: Iterable[str], master: str, insert_page_breaks: bool = False) -> dict[str, str | None]:
    p = container.parsed
    root = p(master)
    assert isinstance(root, etree._Element)

    # Ensure master has a <head>
    head = root.find('h:head', namespaces=XPNSMAP)
    if head is None:
        head = root.makeelement(XHTML('head'))
        container.insert_into_xml(root, head, 0)

    seen_anchors = all_anchors(root)
    seen_stylesheets = set(all_stylesheets(container, master))
    master_body = root.findall('h:body', namespaces=XPNSMAP)[-1]
    master_base = os.path.dirname(master)
    anchor_map: dict[str, dict[str, str]] = {n: {} for n in names if n != master}
    first_anchor_map: dict[str, str | None] = {}
    local_links: list[tuple[_Element, str, dict[str, str]]] = []

    for name in names:
        if name == master:
            continue
        # Insert new stylesheets into master
        for sheet in all_stylesheets(container, name):
            # sheet is None for links that do not point to a file in the book
            if sheet is not None and sheet not in seen_stylesheets:
                seen_stylesheets.add(sheet)
                link = head.makeelement(XHTML('link'), rel='stylesheet', type='text/css', href=container.name_to_href(sheet, master))
                container.insert_into_xml(head, link)

        # Keep explicit self-links pointing to the original file until we
        # know its new anchors. A link to the master may have the same fragment.
        if os.path.dirname(name) != master_base:
            container.replace_links(name, LinkRebaser(container, name, master, rename_self=False))

        root = p(name)
        assert isinstance(root, etree._Element)
        children: list[str | _Element] = []
        for body in root.findall('h:body', namespaces=XPNSMAP):
            children.append(body.text if body.text and body.text.strip() else '\n\n')
            children.extend(body)

        first_child = ''
        for first_child in children:
            if not isinstance(first_child, (str, bytes)):
                break
        if isinstance(first_child, (str, bytes)):
            # body contained only text, no tags, or there is no body
            first_child = root.makeelement(XHTML('p'))
            if children:
                first_child.text, children[0] = cast('str', children[0]), first_child  # the first child is the body text
            else:
                children.append(first_child)

        amap = anchor_map[name]
        remove_name_attributes(root)

        for elem in XPath('./h:body//*[@id]')(root):
            val = elem.get('id')
            if not val:
                continue
            if val in seen_anchors:
                nval = unique_anchor(seen_anchors, val)
                elem.set('id', nval)
                amap[val] = nval
                seen_anchors.add(nval)
            else:
                amap[val] = val
                seen_anchors.add(val)

        if 'id' not in first_child.attrib:
            first_child.set('id', unique_anchor(seen_anchors, 'top'))
            seen_anchors.add(cast('str', first_child.get('id')))
        first_anchor_map[name] = first_child.get('id')

        if insert_page_breaks:
            first_child.set('style', first_child.get('style', '') + '; page-break-before: always')

        amap[''] = cast('str', first_child.get('id'))  # the id is set above if missing
        # Only the contents of the source body survive the merge.
        for anchor in XPath('./@id | ./h:body/@id')(root):
            amap[anchor] = amap['']

        rewrite_idrefs(root, lambda eid: amap.get(eid, eid))  # ruff: ignore[function-uses-loop-variable]

        for child in children:
            if isinstance(child, (str, bytes)):
                add_text(master_body, child)
            else:
                node = copy.deepcopy(child)
                master_body.append(node)
                for link in node.iter(XHTML('a')):
                    if (href := link.get('href', '')).startswith('#'):
                        local_links.append((link, href[1:], amap))

        container.remove_item(name, remove_from_guide=False)

    # Resolve fragments once the ids of all the merged chapters are known.
    for link, fragment, amap in local_links:
        link.set('href', '#' + merged_fragment(fragment, amap, seen_anchors))

    for fname, media_type in container.mime_map.items():
        repl = MergeLinkReplacer(fname, anchor_map, master, container, seen_anchors)
        container.replace_links(fname, repl)

    return first_anchor_map


def merge_css(container: Container, names: Iterable[str], master: str) -> None:
    p = container.parsed
    msheet = container.parsed_stylesheet(master)
    master_base = os.path.dirname(master)
    merged: set[str | None] = set()

    for name in names:
        if name == master:
            continue
        # Rebase links if master is in a different directory
        if os.path.dirname(name) != master_base:
            container.replace_links(name, LinkRebaser(container, name, master))

        sheet = container.parsed_stylesheet(name)

        # Remove charset rules
        for r in sheet.rules.of_type(RuleType.CHARSET):
            sheet.delete_rule(r)
        for rule in sheet.rules:
            # A copy of the rule is added (porting.md §6.11)
            msheet.add(rule)

        container.remove_item(name)
        merged.add(name)

    # Remove links to merged stylesheets in the html files, replacing with a
    # link to the master sheet
    for name, mt in container.mime_map.items():
        if mt in OEB_DOCS:
            removed = False
            root = p(name)
            assert isinstance(root, etree._Element)
            for link in XPath('//h:link[@href]')(root):
                q = container.href_to_name(link.get('href'), name)
                if q in merged:
                    container.remove_from_xml(link)
                    removed = True
            if removed:
                container.dirty(name)
            if removed and master not in set(all_stylesheets(container, name)):
                head = root.find('h:head', namespaces=XPNSMAP)
                if head is not None:
                    link = head.makeelement(XHTML('link'), type='text/css', rel='stylesheet', href=container.name_to_href(master, name))
                    container.insert_into_xml(head, link)


def merge(container: Container, category: str, names: Sequence[str], master: str) -> None:
    """
    Merge the specified files into a single file, automatically migrating all
    links and references to the affected files. The file must all either be HTML or CSS files.

    :param category: Must be either ``'text'`` for HTML files or ``'styles'`` for CSS files
    :param names: The list of files to be merged
    :param master: Which of the merged files is the *master* file, that is, the file that will remain after merging.
    """
    if category not in {'text', 'styles'}:
        raise AbortError(f'Cannot merge files of type: {category}')
    if len(names) < 2:
        raise AbortError('Must specify at least two files to be merged')
    if master not in names:
        raise AbortError(f'The master file ({master}) must be one of the files being merged')

    if category == 'text':
        merge_html(container, names, master)
    elif category == 'styles':
        merge_css(container, names, master)

    container.dirty(master)
