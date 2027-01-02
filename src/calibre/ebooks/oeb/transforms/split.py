# License: GPLv3 Copyright: 2008, Kovid Goyal kovid@kovidgoyal.net

'''
Splitting of the XHTML flows. Splitting can happen on page boundaries or can be
forced at "likely" locations to conform to size limitations. This transform
assumes a prior call to the flatcss transform.
'''

import collections
import copy
import functools
import os
import re
from collections import OrderedDict
from contextlib import suppress
from typing import TYPE_CHECKING, cast

from kgcss import RuleType, Select, Selector, SelectorError, Stylesheet
from lxml import etree
from lxml.etree import XPath as _XPath

from calibre import as_unicode
from calibre.ebooks.oeb.base import OEB_STYLES, XHTML, XHTML_MIME, rewrite_links, unquote_opf_href, urldefrag, urlnormalize
from calibre.ebooks.oeb.base import XPNSMAP as NAMESPACES
from calibre.ebooks.oeb.polish.split import add_text, do_split, split_at_body_children
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from optparse import Values

    from lxml.etree import _Element, _ElementTree

    from calibre.ebooks.oeb.base import TOC, Manifest, OEBBook

    type PageBreak = tuple[_XPath, bool]

XPath = functools.partial(_XPath, namespaces=NAMESPACES)

SPLIT_POINT_ATTR = 'csp'
SPLIT_TABLE_ATTR = 'csptable'
MIN_SPLIT_SIZE = 5 * 1024
MAX_REPEATED_TABLE_HEADER_SIZE = 3 * 1024


def tostring(root: _Element) -> bytes:
    return etree.tostring(root, encoding='utf-8')


class SplitError(ValueError):
    def __init__(self, path: str, root: _Element) -> None:
        size = len(tostring(root)) / 1024.0
        ValueError.__init__(
            self,
            _('Could not find reasonable point at which to split: %(path)s Sub-tree size: %(size)d KB') % dict(path=path, size=size),
        )


def rows_crossed_by_rowspans(root: _Element) -> frozenset[_Element]:
    "The table rows that cannot be split before, because a cell from an earlier row extends into them"
    crossed = set()
    tr = XHTML('tr')
    for group in {row.getparent() for row in root.iter(tr)}:
        assert group is not None  # a <tr> is never the root
        remaining = 0
        for row in group.iterchildren(tr):
            if remaining > 0:
                crossed.add(row)
            remaining -= 1
            for cell in row.iterchildren(XHTML('td'), XHTML('th')):
                try:
                    span = int(cell.get('rowspan', '1'))
                except ValueError:
                    continue
                # zero means all the remaining rows
                remaining = max(remaining, span - 1 if span else len(group))
    return frozenset(crossed)


def places_to_avoid_splitting(root: _Element) -> Iterator[frozenset[_Element]]:
    """
    Progressively smaller sets of elements to not split at. Splitting inside a
    table row or between rows joined by a rowspan breaks the table, so it is
    done only if there is nowhere else to split.
    """
    spanned = rows_crossed_by_rowspans(root)
    tr = XHTML('tr')
    rows = list(root.iter(tr))
    outermost = True
    # The elements inside rows, then inside rows of nested tables and so on, for
    # the sake of tables used for layout. Not done with XPath as //h:tr//* takes
    # quadratic time.
    while inside := frozenset(x for row in rows for x in row.iterdescendants(etree.Element)):
        yield inside | spanned
        if outermost and spanned:
            yield inside
        outermost = False
        rows = [x for x in inside if x.tag == tr]
    if spanned:
        yield spanned
    yield frozenset()


def repeat_table_header(table: _Element, continuation: _Element) -> None:
    "Copy the column definitions and header of table into continuation, the part of it after a split point"
    header = [
        child
        for tag in (XHTML('colgroup'), XHTML('col'), XHTML('thead'))
        # Those containing the split point are still present
        if continuation.find(tag) is None
        for child in table.iterchildren(tag)
    ]
    # A large header would make the parts too large
    if sum(len(tostring(x)) for x in header) > MAX_REPEATED_TABLE_HEADER_SIZE:
        return
    pos = 1 if len(continuation) and continuation[0].tag == XHTML('caption') else 0
    for i, child in enumerate(header):
        clone = copy.deepcopy(child)
        for elem in clone.iter(etree.Element):
            elem.attrib.pop('id', None)
            elem.attrib.pop('name', None)
            elem.set(SPLIT_POINT_ATTR, '1')  # splitting inside the copy achieves nothing
        continuation.insert(pos + i, clone)


def split_element_text(elem: _Element, ranges: Sequence[tuple[int, int]]) -> list[_Element]:
    """
    Copies of elem, each containing only the text in one of ranges (offsets into
    the text of elem), inside the same markup. Carriage returns are removed.
    """

    def clone(src: _Element, parent: _Element | None, keep_anchors: bool) -> _Element:
        attrib = {k: v for k, v in src.attrib.items() if keep_anchors or k not in ('id', 'name')}
        if parent is None:
            return src.makeelement(src.tag, attrib, nsmap=src.nsmap)
        return etree.SubElement(parent, src.tag, attrib)

    parts = [clone(elem, None, True)]
    open_elements = [parts[0]]  # the copies of the elements containing the current position
    pos = 0

    def add(text: str) -> None:
        nonlocal pos
        text = text.replace('\r', '')
        while True:
            start, end = ranges[len(parts) - 1]
            if chunk := text[max(0, start - pos) : max(0, end - pos)]:
                add_text(open_elements[-1], chunk)
            if pos + len(text) <= end or len(parts) == len(ranges):
                break
            parent = None
            for i, src in enumerate(open_elements):
                open_elements[i] = parent = clone(src, parent, False)
            parts.append(open_elements[0])
        pos += len(text)

    def walk(src: _Element) -> None:
        if src.text:
            add(src.text)
        for child in src:
            if isinstance(child.tag, str):
                open_elements.append(clone(child, open_elements[-1], True))
                walk(child)
                open_elements.pop()
            else:  # comments and processing instructions
                node = copy.copy(child)
                node.tail = None
                open_elements[-1].append(node)
            if child.tail:
                add(child.tail)

    walk(elem)
    parts[-1].tail = elem.tail
    return parts


class Split:
    def __init__(
        self, split_on_page_breaks: bool = True, page_breaks_xpath: str | None = None, max_flow_size: int = 0, remove_css_pagebreaks: bool = True
    ) -> None:
        self.split_on_page_breaks = split_on_page_breaks
        self.page_breaks_xpath = page_breaks_xpath
        self.max_flow_size = max_flow_size
        self.page_break_selectors: list[PageBreak] | list[tuple[Selector, bool]] | None = None
        self.remove_css_pagebreaks = remove_css_pagebreaks
        if self.page_breaks_xpath is not None:
            self.page_break_selectors = [(XPath(self.page_breaks_xpath), False)]

    def __call__(self, oeb: OEBBook, opts: Values) -> None:
        self.oeb = oeb
        self.log = oeb.log
        self.log('Splitting markup on page breaks and flow limits, if any...')
        self.opts = opts
        self.map: dict[str, collections.defaultdict[str | None, str]] = {}
        self.nav_href = getattr(opts, 'epub3_nav_href', '')
        self.existing_nav = getattr(opts, 'epub3_nav_parsed', None)
        output_supports_nav = False
        with suppress(Exception):
            output_supports_nav = int(opts.epub_version) >= 3

        def is_nav(item: Manifest.Item) -> bool:
            ans = item.href == self.nav_href and output_supports_nav
            if ans:
                self.log(f'Not splitting {self.nav_href} as it is the EPUB3 nav document')
            return ans

        for item in list(self.oeb.manifest.items):
            if item.spine_position is not None and etree.iselement(item.data) and not is_nav(item):
                self.split_item(item)

        self.fix_links()

    def split_item(self, item: Manifest.Item) -> None:
        page_breaks: list[PageBreak] = []
        page_break_ids: list[str] = []
        if self.split_on_page_breaks:
            page_breaks, page_break_ids = self.find_page_breaks(item)

        splitter = FlowSplitter(item, page_breaks, page_break_ids, self.max_flow_size, self.oeb, self.opts)
        if splitter.was_split:
            am = splitter.anchor_map
            self.map[item.href] = collections.defaultdict(am.default_factory, am)

    def find_page_breaks(self, item: Manifest.Item) -> tuple[list[PageBreak], list[str]]:
        if self.page_break_selectors is None:
            ignored = {'avoid', 'auto', 'inherit', 'never'}
            # Selectors by their text, to match each only once
            selectors: dict[tuple[str, bool], tuple[Selector, bool]] = {}
            for x in self.oeb.manifest:
                if x.media_type not in OEB_STYLES:
                    continue
                sheet = x.data
                assert isinstance(sheet, Stylesheet)  # media_type is in OEB_STYLES
                for rule in sheet.rules.of_type(RuleType.STYLE):
                    for name, before in (('page-break-before', True), ('page-break-after', False)):
                        val = rule.style.get_value(name).strip().lower()
                        if val and val not in ignored:
                            for selector in rule.selectors:
                                selectors.setdefault((selector.text, before), (selector, before))
                            if self.remove_css_pagebreaks:
                                rule.style.remove(name)
            self.page_break_selectors = list(selectors.values())
        if not self.page_break_selectors:
            return [], []
        # Maps page break elements to whether the break is before or after them.
        # Uses a dict rather than setting attributes on elements, as that is
        # slow for large documents.
        page_breaks: dict[_Element, bool] = {}
        root = item.data
        assert isinstance(root, etree._Element)  # only called for items whose data is an element
        # quirks_mode matches ids and classes case-insensitively, as the
        # selector engine used before kgcss did
        select = Select(root, quirks_mode=True)
        body = root.xpath('//h:body', namespaces=NAMESPACES)
        if not body:
            return [], []
        descendants = frozenset(body[0].iterdescendants('*'))

        for selector, before in self.page_break_selectors:
            try:
                matches = select(selector) if isinstance(selector, Selector) else selector(root)
                for elem in matches:
                    tag = elem.tag
                    if (
                        elem in descendants
                        and isinstance(tag, str)
                        and tag.rpartition('}')[2].lower()
                        not in {
                            'html',
                            'body',
                            'head',
                            'style',
                            'script',
                            'meta',
                            'link',
                        }
                    ):
                        page_breaks[elem] = before
            except SelectorError as err:
                text = selector.text if isinstance(selector, Selector) else str(selector)
                self.log.warn(f'Ignoring page breaks specified with invalid CSS selector: {text!r} ({as_unicode(err)})')

        # Remove these attributes in case they are present in the source, as was
        # done when they were used to track page breaks
        for elem in root.xpath('//*[@pb_order or @pb_before]'):
            elem.attrib.pop('pb_order', None)
            elem.attrib.pop('pb_before', None)

        page_break_ids: list[str] = []
        page_breaks_: list[PageBreak] = []
        if not page_breaks:
            return page_breaks_, page_break_ids
        in_document_order = [x for x in body[0].iterdescendants('*') if x in page_breaks]
        for i, x in enumerate(in_document_order):
            x.set('id', x.get('id', f'calibre_pb_{i}'))
            id = x.get('id')
            try:
                xp = XPath(f'//*[@id="{id}"]')
            except Exception:
                try:
                    xp = XPath(f"//*[@id='{id}']")
                except Exception:
                    # The id has both a quote and an apostrophe or some other
                    # Just replace it since I doubt its going to work anywhere else
                    # either
                    id = f'calibre_pb_{i}'
                    x.set('id', id)
                    xp = XPath(f'//*[@id={id!r}]')
            page_breaks_.append((xp, page_breaks[x]))
            page_break_ids.append(id)

        return page_breaks_, page_break_ids

    def fix_links(self) -> None:
        """
        Fix references to the split files in other content files.
        """
        seen = set()
        for item in self.oeb.manifest:
            if etree.iselement(item.data):
                self.current_item = item
                rewrite_links(item.data, self.rewrite_links)
                seen.add(item.data)
        if self.existing_nav is not None and self.existing_nav not in seen:
            seen.add(self.existing_nav)
            from calibre.ebooks.oeb.base import Manifest

            # The nav is not in the manifest, its links are relative to its own href
            self.current_item = Manifest.Item(self.oeb, 'calibre_existing_nav', self.nav_href, XHTML_MIME, data=self.existing_nav)
            rewrite_links(self.existing_nav, self.rewrite_links)

    def rewrite_links(self, url: str) -> str:
        href, frag = urldefrag(url)
        try:
            href = self.current_item.abshref(href)
        except ValueError:
            # Unparsable URL
            return url
        try:
            href = urlnormalize(href)
        except ValueError:
            # href has non utf-8 quoting
            return url
        if href in self.map:
            anchor_map = self.map[href]
            nhref = anchor_map[frag or None]
            nhref = self.current_item.relhref(nhref)
            if frag:
                nhref = '#'.join((unquote_opf_href(nhref), frag))

            return nhref
        return url


class FlowSplitter:
    "The actual splitting logic"

    def __init__(self, item: Manifest.Item, page_breaks: list[PageBreak], page_break_ids: list[str], max_flow_size: int, oeb: OEBBook, opts: Values) -> None:
        self.item = item
        self.oeb = oeb
        self.opts = opts
        self.log = oeb.log
        self.page_breaks = page_breaks
        self.page_break_ids = page_break_ids
        self.max_flow_size = max_flow_size
        self.csp_counter = 0

        root = self.item.data
        assert isinstance(root, etree._Element)  # only items whose data is an element are split
        self.trees: list[_ElementTree] = [root.getroottree()]
        self.splitting_on_page_breaks = True
        if self.page_breaks:
            self.split_on_page_breaks(self.trees[0])
        self.splitting_on_page_breaks = False

        if self.max_flow_size > 0:
            lt_found = False
            self.log(f'\tLooking for large trees in {item.href}...')
            trees = list(self.trees)
            self.tree_map: dict[_ElementTree, list[_ElementTree]] = {}
            for i, tree in enumerate(trees):
                size = len(tostring(tree.getroot()))
                if size > self.max_flow_size:
                    self.log(f'\tFound large tree #{i}')
                    lt_found = True
                    self.split_trees = []
                    self.split_to_size(tree)
                    self.tree_map[tree] = self.split_trees
            if not lt_found:
                self.log('\tNo large trees found')
            self.trees = []
            for x in trees:
                self.trees.extend(self.tree_map.get(x, [x]))

        self.was_split = len(self.trees) > 1
        if self.was_split:
            self.log(f'\tSplit into {len(self.trees)} parts')
        self.commit()

    def split_on_page_breaks(self, orig_tree: _ElementTree) -> None:
        ordered_ids: OrderedDict[str, PageBreak] = OrderedDict()
        page_break_map: dict[str, PageBreak] = {}
        for pb_id, pb in zip(self.page_break_ids, self.page_breaks, strict=True):
            page_break_map.setdefault(pb_id, pb)
        split_points: list[tuple[_Element, bool]] = []
        has_duplicate_ids = False
        # Not //* as libxml2 can take quadratic time to sort its results
        for elem in orig_tree.xpath('/descendant::*[@id]'):
            elem_id = elem.get('id')
            if elem_id in page_break_map:
                if elem_id in ordered_ids:
                    has_duplicate_ids = True
                else:
                    ordered_ids[elem_id] = pb = page_break_map[elem_id]
                    split_points.append((elem, pb[1]))

        self.trees = [orig_tree]
        if split_points and not has_duplicate_ids:
            # Fast path for the common case of split points that are all
            # children of <body>, avoids copying the tree once per split point
            trees = split_at_body_children(orig_tree, split_points, self.log)
            if trees is not None:
                for split_point, _before in split_points:
                    self.log.debug('\t\tSplitting on page-break at id={}'.format(split_point.get('id')))
                self.trees = trees
                ordered_ids.clear()
        while ordered_ids:
            pb_id, (pattern, before) = next(iter(ordered_ids.items()))
            del ordered_ids[pb_id]
            for i in range(len(self.trees) - 1, -1, -1):
                tree = self.trees[i]
                elem = pattern(tree)
                if elem:
                    self.log.debug('\t\tSplitting on page-break at id={}'.format(elem[0].get('id')))
                    before_tree, after_tree = self.do_split(tree, elem[0], before)
                    self.trees[i : i + 1] = [before_tree, after_tree]
                    break

        trees, ids = [], set()
        for tree in self.trees:
            root = tree.getroot()
            if self.is_page_empty(root):
                discarded_ids = root.xpath('//*[@id]')
                for x in discarded_ids:
                    x = x.get('id')
                    if not x.startswith('calibre_'):
                        ids.add(x)
            else:
                if ids:
                    body = self.get_body(root)
                    if body is not None:
                        existing_ids = frozenset(body.xpath('//*/@id'))
                        for x in ids - existing_ids:
                            body.insert(0, body.makeelement(XHTML('div'), id=x, style='height:0pt'))
                ids = set()
                trees.append(tree)
        self.trees = trees

    def get_body(self, root: _Element) -> _Element | None:
        body = root.xpath('//h:body', namespaces=NAMESPACES)
        if not body:
            return None
        return body[0]

    def do_split(self, tree: _ElementTree, split_point: _Element, before: bool) -> tuple[_ElementTree, _ElementTree]:
        """
        Split ``tree`` into a *before* and *after* tree at ``split_point``.

        :param before: If True tree is split before split_point, otherwise after split_point
        :return: before_tree, after_tree
        """
        return do_split(split_point, self.log, before=before)

    def is_page_empty(self, root: _Element) -> bool:
        body = self.get_body(root)
        if body is None:
            return False
        txt = re.sub(r'\s+|\xa0', '', etree.tostring(body, method='text', encoding='unicode'))
        if len(txt):
            return False
        for img in root.xpath('//h:img', namespaces=NAMESPACES):
            if img.get('style', '') != 'display:none':
                return False
        if root.xpath('//*[local-name() = "svg"]'):
            return False
        return True

    def split_text(self, text: str, root: _Element, size: int) -> tuple[list[str], str]:
        self.log.debug(f'\t\t\tSplitting text of length: {len(text)}')
        rest = text.replace('\r', '')
        for sep in ('\n\n', '\n'):
            parts = rest.split(sep)
            if max(map(len, parts)) <= size:
                break
        else:
            raise SplitError('Cannot split as file contains a <pre> tag with a very large line', root)
        self.log.debug(f'\t\t\t\tFound {len(parts)} parts')
        ans: list[str] = []
        buf = parts[0]
        for part in parts[1:]:
            if not buf or len(buf) + len(part) < size:
                buf += sep + part
            else:
                ans.append(buf)
                buf = part
        ans.append(buf)
        return ans, sep

    def split_pre(self, pre: _Element, root: _Element, size: int) -> bool:
        "Replace pre with multiple <pre> tags having at most about size characters of text each"
        frags, sep = self.split_text(str(pre.xpath('string()')), root, size)
        if len(frags) < 2:
            return False
        ranges, start = [], 0
        for frag in frags:
            ranges.append((start, start + len(frag)))
            start += len(frag) + len(sep)
        parent = pre.getparent()
        assert parent is not None  # a <pre> is never the root
        i = parent.index(pre)
        parent[i : i + 1] = split_element_text(pre, ranges)
        return True

    def split_pres_with_markup(self, root: _Element) -> bool:
        """
        Split large <pre> tags that contain other tags, such as <code>. Done only
        when there is nowhere else to split, as it is better to keep them whole.
        """
        changed = False
        for pre in XPath('//h:pre[*]')(root):
            size = len(tostring(pre))
            if size > self.max_flow_size * 0.5:
                self.log.debug('\t\tSplitting large <pre> tag containing markup')
                pre.attrib.pop(SPLIT_POINT_ATTR, None)
                # The markup counts towards the size of the parts
                text_size = len(str(pre.xpath('string()')))
                changed |= self.split_pre(pre, root, int(0.2 * self.max_flow_size * text_size / size))
        return changed

    def split_to_size(self, tree: _ElementTree) -> None:
        self.log.debug('\t\tSplitting...')
        root = tree.getroot()
        # Split large <pre> tags if they contain only text
        for pre in XPath('//h:pre')(root):
            if len(tuple(pre.iterchildren(etree.Element))) > 0:
                continue
            if pre.text and len(pre.text) > self.max_flow_size * 0.5:
                self.log.debug('\t\tSplitting large <pre> tag')
                self.split_pre(pre, root, int(0.2 * self.max_flow_size))

        split_point, before = self.find_split_point(root)
        if split_point is None:
            if self.split_pres_with_markup(root):
                self.split_to_size(tree)
                return
            raise SplitError(self.item.href, root)
        self.log.debug('\t\t\tSplit point:', split_point.tag, tree.getpath(split_point))

        tables = tuple(split_point.iterancestors(XHTML('table')))
        for i, table in enumerate(tables):
            table.set(SPLIT_TABLE_ATTR, str(i))
        trees = self.do_split(tree, split_point, before)
        continuations = []
        for i, table in enumerate(tables):
            del table.attrib[SPLIT_TABLE_ATTR]
            for t in trees:
                for elem in t.getroot().xpath(f'//*[@{SPLIT_TABLE_ATTR}="{i}"]'):
                    del elem.attrib[SPLIT_TABLE_ATTR]
                    if t is trees[1]:
                        continuations.append((table, elem))
        sizes = [len(tostring(t.getroot())) for t in trees]
        if min(sizes) < MIN_SPLIT_SIZE:
            self.log.debug('\t\t\tSplit tree too small')
            self.discard_hopeless_split_points(root, split_point, sizes)
            self.split_to_size(tree)
            return

        # Done after the size check above, so that the copies do not count towards it
        for table, continuation in continuations:
            repeat_table_header(table, continuation)
        sizes[1] = len(tostring(trees[1].getroot()))

        for t, size in zip(trees, sizes):
            r = t.getroot()
            if self.is_page_empty(r):
                continue
            elif size <= self.max_flow_size:
                self.split_trees.append(t)
                self.log.debug(f'\t\t\tCommitted sub-tree #{len(self.split_trees)} ({size / 1024.0} KB)')
            else:
                self.log.debug(f'\t\t\tSplit tree still too large: {size / 1024.0} KB')
                self.split_to_size(t)

    def discard_hopeless_split_points(self, root: _Element, split_point: _Element, sizes: Sequence[int]) -> None:
        """
        If splitting before a row or list item leaves too little before it,
        then so will splitting before any earlier one, and similarly for after.
        Marking them all avoids trying every one of thousands of them in turn.
        """
        tag = split_point.tag
        assert isinstance(tag, str)  # split points are always elements
        if tag not in (XHTML('tr'), XHTML('dt'), XHTML('dd')):
            return
        elems = list(root.iter(tag))
        i = elems.index(split_point)
        before, after = sizes
        for elem in (elems[:i] if before < MIN_SPLIT_SIZE else []) + (elems[i + 1 :] if after < MIN_SPLIT_SIZE else []):
            elem.set(SPLIT_POINT_ATTR, '1')

    def find_split_point(self, root: _Element) -> tuple[_Element | None, bool]:
        '''
        Find the tag at which to split the tree rooted at `root`.
        Search order is:
            * Heading tags
            * <div> tags
            * <pre> tags
            * <hr> tags
            * <p> tags
            * <br> tags
            * <li> tags
            * <tr>, <dt> and <dd> tags

        We try to split in the "middle" of the file (as defined by tag counts.
        Places inside table rows are used only when nothing else is available.
        '''

        def pick_elem(elems: list[_Element], avoid: frozenset[_Element]) -> _Element | None:
            if elems:
                elems = [i for i in elems if i.get(SPLIT_POINT_ATTR, '0') != '1' and i not in avoid]
                if elems:
                    i = int(len(elems) // 2)
                    elems[i].set(SPLIT_POINT_ATTR, '1')
                    return elems[i]

        paths = (
            '//*[re:match(name(), "h[1-6]", "i")]',
            '/h:html/h:body/h:div',
            '//h:pre',
            '//h:hr',
            '//h:p',
            '//h:div',
            '//h:br',
            '//h:li',
            '//h:tr',
            '//h:dt',
            '//h:dd',
        )
        for avoid in places_to_avoid_splitting(root):
            for path in paths:
                elems = root.xpath(path, namespaces=NAMESPACES)
                elem = pick_elem(elems, avoid)
                if elem is not None:
                    try:
                        XPath(elem.getroottree().getpath(elem))
                    except Exception:
                        continue
                    return elem, True

        return None, True

    def split_href(self, index: int) -> str:
        "The href for the split file at index, the original href can contain percent encoded characters anywhere, including in its extension"
        base, ext = os.path.splitext(self.item.href)
        return f'{base}_split_{index:03d}{ext}'

    def commit(self) -> None:
        """
        Commit all changes caused by the split. Calculates an *anchor_map* for
        all anchors in the original tree. Internal links are re-directed. The
        original file is deleted and the split files are saved.
        """
        if not self.was_split:
            return
        first_href = self.split_href(0)
        self.anchor_map: collections.defaultdict[str | None, str] = collections.defaultdict(lambda: first_href)
        self.files: list[str] = []

        for i, tree in enumerate(self.trees):
            root = tree.getroot()
            self.files.append(self.split_href(i))
            # Not //* as libxml2 can take quadratic time to sort its results
            for elem in root.xpath('/descendant::*[@id or @name]'):
                for anchor in elem.get('id', ''), elem.get('name', ''):
                    if anchor != '' and anchor not in self.anchor_map:
                        self.anchor_map[anchor] = self.files[-1]
            for elem in root.xpath(f'//*[@{SPLIT_POINT_ATTR}]'):
                elem.attrib.pop(SPLIT_POINT_ATTR, '0')

        spine_pos = cast('int', self.item.spine_position)  # only items in the spine are split

        for current, tree in zip(*map(reversed, (self.files, self.trees))):
            for a in tree.getroot().xpath('//h:a[@href]', namespaces=NAMESPACES):
                href = a.get('href').strip()
                if href.startswith('#'):
                    anchor = href[1:]
                    file = self.anchor_map[anchor]
                    file = self.item.relhref(file)
                    if file != current:
                        a.set('href', file + href)

            new_id = self.oeb.manifest.generate(id=self.item.id)[0]
            new_item = self.oeb.manifest.add(new_id, current, self.item.media_type, data=tree.getroot())
            self.oeb.spine.insert(spine_pos, new_item, self.item.linear)

        if self.oeb.guide:
            for ref in self.oeb.guide.values():
                href, frag = urldefrag(ref.href)
                if href == self.item.href:
                    nhref = self.anchor_map[frag or None]
                    if frag:
                        nhref = f'{nhref}#{frag}'
                    ref.href = nhref

        def fix_toc_entry(toc: TOC) -> None:

            if toc.href:
                href, frag = urldefrag(toc.href)
                if href == self.item.href:
                    nhref = self.anchor_map[frag or None]
                    if frag:
                        nhref = f'{nhref}#{frag}'
                    toc.href = nhref
            for x in toc:
                fix_toc_entry(x)

        if self.oeb.toc:
            fix_toc_entry(self.oeb.toc)

        if self.oeb.pages:
            for page in self.oeb.pages:
                href, frag = urldefrag(page.href)
                if href == self.item.href:
                    nhref = self.anchor_map[frag or None]
                    if frag:
                        nhref = f'{nhref}#{frag}'
                    page.href = nhref

        self.oeb.manifest.remove(self.item)
