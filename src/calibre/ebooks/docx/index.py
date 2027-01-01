#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

from operator import itemgetter
from typing import TYPE_CHECKING, cast

from lxml import etree

from calibre.utils.icu import partition_by_first_letter, sort_key

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from lxml.etree import _Element
    from lxml.html import HtmlElement

    from calibre.ebooks.docx.fields import Field, ParsedField, XEField
    from calibre.ebooks.docx.names import XPathFunc
    from calibre.utils.logging import Log


def get_applicable_xe_fields(index: ParsedField, xe_fields: list[XEField], XPath: XPathFunc, expand: Callable[[str], str]) -> list[XEField]:
    iet = index.get('entry-type', None)
    # Like Word, ignore entries that have no text
    xe_fields = [xe for xe in xe_fields if xe.get('entry-type', None) == iet and xe.get('text', '').strip()]

    lr = index.get('letter-range', None)
    if lr is not None:
        sl, el = lr.partition('-')[0::2]
        sl, el = sl.strip().casefold(), el.strip().casefold()  # Word ignores case
        if sl and el:

            def inrange(text: str) -> bool:
                return sl <= text[0].casefold() <= el

            xe_fields = [xe for xe in xe_fields if inrange(xe['text'])]

    bmark = index.get('bookmark', None)
    if bmark is None or not xe_fields:
        return xe_fields
    name_attr, id_attr = expand('w:name'), expand('w:id')
    bm_start, bm_end, fld_char = expand('w:bookmarkStart'), expand('w:bookmarkEnd'), expand('w:fldChar')
    wanted = bmark.casefold()  # Word ignores the case of bookmark names
    active_ids: set[str | None] = set()
    inside: set[_Element] = set()
    # Bookmarks are pairs of empty elements, so walk the document in order
    for elem in xe_fields[0]['start_elem'].getroottree().getroot().iter(bm_start, bm_end, fld_char):
        if elem.tag == bm_start:
            if elem.get(name_attr, '').casefold() == wanted:
                active_ids.add(elem.get(id_attr))
        elif elem.tag == bm_end:
            active_ids.discard(elem.get(id_attr))
        elif active_ids:
            inside.add(elem)

    return [xe for xe in xe_fields if xe['start_elem'] in inside]


def make_block(expand: Callable[[str], str], style: str | None, parent: _Element, pos: int) -> tuple[_Element, _Element]:
    p = parent.makeelement(expand('w:p'))
    parent.insert(pos, p)
    if style is not None:
        ppr = p.makeelement(expand('w:pPr'))
        p.append(ppr)
        ps = ppr.makeelement(expand('w:pStyle'))
        ppr.append(ps)
        ps.set(expand('w:val'), style)
    r = p.makeelement(expand('w:r'))
    p.append(r)
    t = r.makeelement(expand('w:t'))
    t.set(expand('xml:space'), 'preserve')
    r.append(t)
    return p, t


def has_content(run: _Element, expand: Callable[[str], str]) -> bool:
    ignored = {expand('w:rPr'), expand('w:instrText'), expand('w:fldChar')}
    return any(child.tag not in ignored for child in run)


def remove_element(elem: _Element) -> None:
    parent = elem.getparent()
    assert parent is not None  # paragraphs and runs always have a parent
    parent.remove(elem)


def remove_cached_result(field: Field, expand: Callable[[str], str]) -> tuple[_Element, int] | None:
    """
    Remove the index Word generated, keeping any other text in the paragraphs
    the field starts and ends in. Return the position for the new index.
    """
    p_tag, r_tag = expand('w:p'), expand('w:r')
    is_simple = field.start.tag == expand('w:fldSimple')
    begin = field.start if is_simple else field.start.getparent()
    assert begin is not None  # fldChar elements are always inside a run
    first = next(begin.iterancestors(p_tag), None)
    if first is None:
        return None
    parent = first.getparent()
    assert parent is not None  # paragraphs always have a parent
    end = None if field.end is None else field.end.getparent()

    # The part of the first paragraph occupied by the field
    items = list(first.iter(r_tag, expand('w:fldSimple')))
    start = items.index(begin)
    if is_simple:
        inner = set(begin.iter())
        result, following = [begin], [x for x in items[start + 1 :] if x not in inner]
    elif end in items:
        stop = items.index(end)
        result, following = items[start + 1 : stop], items[stop:]
    else:
        result, following = items[start + 1 :], []
    text_before = any(x.tag == r_tag and has_content(x, expand) for x in items[: start + (0 if is_simple else 1)])
    text_after = any(has_content(x, expand) for x in following)

    for p in field.contents:
        if p.tag != p_tag:
            continue
        runs = list(p.iter(r_tag))
        if end in runs:
            stop = runs.index(end)
            if any(has_content(x, expand) for x in runs[stop:]):
                for run in runs[:stop]:
                    remove_element(run)
                continue
        remove_element(p)

    idx = parent.index(first)
    # A paragraph with section properties cannot be removed without losing the
    # section break
    if text_before or text_after or first.find(f'{expand("w:pPr")}/{expand("w:sectPr")}') is not None:
        for x in result:
            remove_element(x)
        return parent, idx + 1 if text_before else idx
    remove_element(first)
    return parent, idx


def add_xe(xe: XEField, t: _Element, expand: Callable[[str], str]) -> tuple[str, _Element]:
    run = t.getparent()
    assert run is not None  # t was added to a run by make_block()
    t.text = xe.get('text') or ' '
    pt = xe.get('page-number-text', None)

    if pt:
        p = run.getparent()
        assert p is not None
        r = p.makeelement(expand('w:r'))
        p.append(r)
        t2 = r.makeelement(expand('w:t'))
        t2.set(expand('xml:space'), 'preserve')
        t2.text = f' [{pt}]'
        r.append(t2)
    return xe['anchor'], run


def heading_for_group(template: str, letter: str) -> str:
    """
    The heading Word creates for the group of entries starting with letter from
    the text of the \\h switch, in which the letter A stands for the group letter.
    """
    first = next((i for i, c in enumerate(template) if c.isalpha()), None)
    if first is None:
        return template
    if template[first] not in 'aA':
        return ''  # Word creates a blank line
    return ''.join(letter if i == first or c == 'A' else c for i, c in enumerate(template))


def process_index(
    field: Field, index: ParsedField, xe_fields: list[XEField], log: Log, XPath: XPathFunc, expand: Callable[[str], str]
) -> tuple[list[tuple[str, _Element]], list[_Element]]:
    """
    We remove all the word generated index markup and replace it with our own
    that is more suitable for an ebook.
    """
    xe_fields = get_applicable_xe_fields(index, xe_fields, XPath, expand)
    # With nothing to replace it with, leave the index Word generated alone
    if not xe_fields:
        return [], []

    styles: list[str] = []
    heading_text = index.get('heading', None)
    heading_style = 'IndexHeading'
    for elem in field.contents:
        if elem.tag == expand('w:p'):
            s = XPath('descendant::pStyle/@w:val')(elem)
            if s:
                styles.append(s[0])
    start_pos = remove_cached_result(field, expand)
    if start_pos is None:
        return [], []

    if heading_text:
        groups = partition_by_first_letter(xe_fields, key=itemgetter('text'))
        items: list[str | XEField] = []
        for key, fields in groups.items():
            items.append(key), items.extend(fields)
        if styles:
            heading_style = styles[0]
    else:
        items = sorted(xe_fields, key=lambda x: sort_key(x['text']))

    hyperlinks: list[tuple[str, _Element]] = []
    blocks: list[_Element] = []
    for item in reversed(items):
        is_heading = not isinstance(item, dict)
        style = heading_style if is_heading else None
        p, t = make_block(expand, style, *start_pos)
        if is_heading:
            # items only contains headings when heading_text is not empty
            t.text = heading_for_group(cast('str', heading_text), cast('str', item))
        else:
            hyperlinks.append(add_xe(item, t, expand))
            blocks.append(p)

    return hyperlinks, blocks


def split_up_block(container: HtmlElement, a: HtmlElement, parts: list[str], ldict: dict[HtmlElement, int], tdict: dict[HtmlElement, str]) -> None:
    style = 'display:block; margin-left: %.3gem'
    prefix = parts[:-1]
    # Move all existing content, such as the page number text, into the span
    # for the entry itself, so that the level spans are the only children of
    # container, which merge_blocks() relies on
    entry = container.makeelement('span', style=style % (len(prefix) * 1.5))
    entry.text, container.text = container.text, None
    for child in tuple(container):
        entry.append(child)
    for i, x in enumerate(prefix):
        span = container.makeelement('span', style=style % (1.5 * i))
        span.text = x
        ldict[span], tdict[span] = i, x
        container.append(span)
    container.append(entry)
    ldict[entry], tdict[entry] = len(prefix), parts[-1]


'''
The merge algorithm is a little tricky.
We start with a list of elementary blocks. Each is an HtmlElement, a p node
whose children are one span per level of the index entry. The last span
contains the link, and the earlier ones are just text.
The list is in reverse order from what we want in the index.
There is a dictionary ldict which records the level of each span and a
dictionary tdict which records the entry text of each span.

Now we want to do a reduce-like operation, combining all blocks with the same
top level index entry into a single block representing the structure of all
references, subentries, etc. under that top entry.
Here's the algorithm.

Given a block p and the next block n, and the top level entries p1 and n1 in each
block, which we assume have the same text:

Start with (p, p1) and (n, n1).

Given (p, p1, ..., pk) and (n, n1, ..., nk) which we want to merge:

If there are no more levels in n, and we have a link in nk,
then add the link from nk to the links for pk.
This might be the first link for pk, or we might get a list of references.

Otherwise nk+1 is the next level in n. Look for a matching entry in p. It must have
the same text, it must follow pk, it must come before we find any other p entries at
the same level as pk, and it must have the same level as nk+1.

If we find such a matching entry, go back to the start with (p ... pk+1) and (n ... nk+1).

If there is no matching entry, then because of the original reversed order we want
to insert nk+1 and all following entries from n into p immediately following pk.
'''


def find_match(prev_block: HtmlElement, pind: int, nextent: HtmlElement, ldict: dict[HtmlElement, int], tdict: dict[HtmlElement, str]) -> int:
    curlevel = ldict.get(prev_block[pind], -1)
    if curlevel < 0:
        return -1
    for p in range(pind + 1, len(prev_block)):
        trylev = ldict.get(prev_block[p], -1)
        if trylev <= curlevel:
            return -1
        if trylev > (curlevel + 1):
            continue
        # Compare entry text not text_content() as entries that have had
        # links merged into them contain multiple copies of the text
        if tdict.get(prev_block[p]) == tdict.get(nextent):
            return p
    return -1


def add_link(pent: HtmlElement, nent: HtmlElement) -> None:
    # Move the link and any associated content such as the page number text
    # from nent to pent. If there is no link, leave it as text.
    if not nent.xpath('descendant::a'):
        return
    children = tuple(nent)
    if pent.xpath('descendant::a'):
        # Put on same line with a comma. Blocks are merged in reverse order,
        # so put the links from nent first to keep references in document order.
        last = children[-1]
        last.tail = (last.tail or '').rstrip() + ', '
        for i, child in enumerate(children):
            pent.insert(i, child)
    else:
        # substitute link for plain text in pent
        pent.text = None
        for child in children:
            pent.append(child)


def merge_blocks(
    prev_block: HtmlElement,
    next_block: HtmlElement,
    pind: int,
    nind: int,
    next_path: Sequence[str],
    ldict: dict[HtmlElement, int],
    tdict: dict[HtmlElement, str],
) -> None:
    # First elements match. Any more in next?
    if len(next_path) == (nind + 1):
        add_link(prev_block[pind], next_block[nind])
        return

    nind = nind + 1
    nextent = next_block[nind]
    prevent = find_match(prev_block, pind, nextent, ldict, tdict)
    if prevent > 0:
        merge_blocks(prev_block, next_block, prevent, nind, next_path, ldict, tdict)
        return

    # Want to insert elements into previous block
    while nind < len(next_block):
        # insert takes it out of old
        pind = pind + 1
        prev_block.insert(pind, next_block[nind])


def polish_index_markup(index: ParsedField | None, blocks: list[HtmlElement]) -> None:
    # Blocks are in reverse order at this point
    path_map: dict[HtmlElement, list[str]] = {}
    containers: dict[HtmlElement, HtmlElement] = {}
    ldict: dict[HtmlElement, int] = {}
    tdict: dict[HtmlElement, str] = {}
    for block in blocks:
        cls = block.get('class', '') or ''
        block.set('class', (cls + ' index-entry').lstrip())
        a = block.xpath('descendant::a[1]')
        if not a:
            # No link, leave the block as is
            continue
        a = a[0]
        text = etree.tostring(a, method='text', with_tail=False, encoding='unicode').strip()
        parts = [x.strip() for x in text.split(':')]
        parts = [x for x in parts if x] or [text]
        if ':' in text:
            a.text = parts[-1]
        path_map[block] = parts
        containers[block] = a.getparent()
        split_up_block(containers[block], a, parts, ldict, tdict)

    # We want a single block for each main entry
    blocks = [b for b in blocks if b in path_map]
    if not blocks:
        return
    prev_block = blocks[0]
    for block in blocks[1:]:
        pp, pn = path_map[prev_block], path_map[block]
        if pp[0] == pn[0]:
            merge_blocks(containers[prev_block], containers[block], 0, 0, pn, ldict, tdict)
            if not block.xpath('descendant::a'):
                # Everything in block has been merged into prev_block
                parent = block.getparent()
                assert parent is not None  # blocks are inside the body
                parent.remove(block)
        else:
            prev_block = block

    # Put separate entries on separate lines. The spans are display:block but
    # adjacent spans with the same style are merged later in the conversion.
    for block in blocks:
        if block.getparent() is not None:
            for span in containers[block]:
                span.append(span.makeelement('br'))
