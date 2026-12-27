# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Form HTML lists from the list paragraphs in the XML produced by rtf2xml
"""

import re
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple

from lxml import etree

from calibre.ebooks.metadata import roman

if TYPE_CHECKING:
    from collections.abc import Iterator

    from lxml.etree import _Element

NS = 'http://rtf2xml.sourceforge.net/'
# Elements that only group paragraphs, they have no effect on the HTML
GROUPS = (f'{{{NS}}}style-group', f'{{{NS}}}border-group')
PARAGRAPH = f'{{{NS}}}paragraph-definition'
TABLE = f'{{{NS}}}table'
# The CSS list-style-type for the number formats, as named by rtf2xml
NUMBER_STYLES = {
    'Arabic': 'decimal',
    'uppercase Roman numeral': 'upper-roman',
    'lowercase Roman numeral': 'lower-roman',
    'uppercase letter': 'upper-alpha',
    'lowercase letter': 'lower-alpha',
    'Arabic with leading zero': 'decimal-leading-zero',
    'No number': 'none',
}
BULLET_STYLES = {
    '': 'disc',
    '\u2022': 'disc',
    '\u00b7': 'disc',
    '\u25cf': 'disc',
    '\u25e6': 'circle',
    '\u25cb': 'circle',
    'o': 'circle',
    '\u25aa': 'square',
    '\u25a0': 'square',
    '\u00a7': 'square',
}
ROMAN_DIGITS = {'i': 1, 'v': 5, 'x': 10, 'l': 50, 'c': 100, 'd': 500, 'm': 1000}


class Level(NamedTuple):
    number_format: str
    start: int


class Item(NamedTuple):
    # A paragraph that is a list item
    level: int
    indent: float
    list_key: str  # the same for all paragraphs of a list
    override: str  # the value of \ls
    ordered: bool
    style: str  # CSS list-style-type
    number: int


class OpenList:
    def __init__(self, item: Item, elem: _Element) -> None:
        self.elem = elem
        self.first = self.last = item
        self.items: list[tuple[_Element, int]] = []

    def continues_with(self, item: Item) -> bool:
        last = self.last
        if (item.list_key, item.ordered, item.style) != (last.list_key, last.ordered, last.style):
            return False
        # Numbering that starts again from one is a new list, unless it is
        # counting down
        return not (item.ordered and item.override != last.override and item.number == 1 and last.number != 2)

    def add(self, item: Item, para: _Element) -> None:
        li = etree.SubElement(self.elem, f'{{{NS}}}item')
        li.append(para)
        self.items.append((li, item.number))
        self.last = item

    def set_numbers(self) -> None:
        if not self.first.ordered:
            return
        numbers = [number for _, number in self.items]
        if len(numbers) > 1 and all(a - 1 == b for a, b in pairwise(numbers)):
            self.elem.set('reversed', 'reversed')
            if numbers[0] != len(numbers):
                self.elem.set('start', str(numbers[0]))
            return
        expected = 1
        for i, (li, number) in enumerate(self.items):
            if number != expected:
                if i == 0:
                    self.elem.set('start', str(number))
                else:
                    li.set('value', str(number))
            expected = number + 1


def as_int(val: str | None, default: int = 0) -> int:
    try:
        return int(val or '')
    except ValueError:
        return default


def as_float(val: str | None) -> float:
    try:
        return float(val or '')
    except ValueError:
        return 0


def parse_marker(marker: str, number_format: str) -> int | None:
    # The number in a marker such as 3. or (c) or 1.iv
    if number_format.startswith('Arabic'):
        numbers = re.findall(r'[0-9]+', marker)
        return int(numbers[-1][:9]) if numbers else None
    words = re.findall(r'[a-zA-Z]+', marker)
    if not words:
        return None
    word = words[-1].lower()
    if number_format.endswith('Roman numeral'):
        if not set(word) <= set(ROMAN_DIGITS):
            return None
        values = [ROMAN_DIGITS[x] for x in word]
        ans = sum(-x if x < y else x for x, y in zip(values, [*values[1:], 0]))
        return ans if ans >= 4000 or roman(ans).lower() == word else None
    if number_format.endswith('letter') and len(set(word)) == 1:
        # a, b, ... z, aa, bb, ...
        return 26 * (len(word) - 1) + ord(word[0]) - ord('a') + 1
    return None


def css_string(text: str) -> str:
    return '"' + re.sub(r'["\\\x00-\x1f]', lambda m: f'\\{ord(m.group()):x} ', text) + '"'


class Numbering:
    # The information about lists from the list and override tables

    def __init__(self, doc: _Element) -> None:
        self.levels: dict[str, list[Level]] = {}
        for table in doc.iter(f'{{{NS}}}list-in-table'):
            self.levels[table.get('list-table-id', '')] = [
                Level(x.get('numbering-type', 'Arabic'), as_int(x.get('list-number-start'), 1)) for x in table.iterchildren(f'{{{NS}}}level-in-table')
            ]
        self.overrides = {x.get('list-id', ''): x.get('list-table-id', '') for x in doc.iter(f'{{{NS}}}override-list')}
        # The number of the last item at each level of each list
        self.counters: dict[str, dict[int, int]] = {}

    def item(self, para: _Element) -> Item | None:
        override = para.get('list-id')
        if not override or override == '0' or para.get('name', '').startswith('heading '):
            return None
        level = max(0, as_int(para.get('list-level')))
        list_key = self.overrides.get(override, f'ls{override}')
        levels = self.levels.get(list_key)
        marker = ''.join(para.xpath('./*[local-name()="para"]/*[local-name()="list-text"]//text()')).strip()
        if levels:
            info = levels[min(level, len(levels) - 1)]
        else:
            info = Level('Arabic' if re.search(r'[0-9]', marker) else 'bullet', 1)

        counters = self.counters.setdefault(list_key, {})
        number = None if info.number_format == 'bullet' else parse_marker(marker, info.number_format)
        if number is None:
            number = counters[level] + 1 if level in counters else info.start
        counters[level] = number
        # The levels below start again
        for deeper in [x for x in counters if x > level]:
            del counters[deeper]

        ordered = info.number_format not in ('bullet', 'No number')
        if info.number_format == 'bullet':
            style = BULLET_STYLES.get(marker) or css_string(f'{marker} ')
        else:
            style = NUMBER_STYLES.get(info.number_format, 'decimal')
        return Item(level, as_float(para.get('left-indent')), list_key, override, ordered, style, number)


def remove_indent(para: _Element) -> None:
    # The list takes care of the indentation. The CSS for a paragraph is that of
    # its style number, so a different one is needed.
    para.attrib.pop('left-indent', None)
    para.attrib.pop('first-line-indent', None)
    para.set('style-number', para.get('style-number', '') + '-list')


class ListBuilder:
    # Forms lists from the children of a single element

    def __init__(self, parent: _Element) -> None:
        self.parent = parent
        self.stack: list[OpenList] = []
        # Tables that are part of the current item if the list continues after them
        self.tables: list[_Element] = []

    def current_item(self) -> _Element:
        return self.stack[-1].items[-1][0]

    def close(self, depth: int = 0) -> None:
        while len(self.stack) > depth:
            self.stack.pop().set_numbers()

    def flush_tables(self) -> None:
        for table in self.tables:
            self.parent.append(table)
        self.tables.clear()

    def take_tables(self) -> None:
        for table in self.tables:
            self.current_item().append(table)
        self.tables.clear()

    def end(self) -> None:
        self.close()
        self.flush_tables()

    def add_item(self, item: Item, para: _Element) -> None:
        depth = len(self.stack)
        while depth:
            last = self.stack[depth - 1].last
            if last.level > item.level or (last.level == item.level and last.indent > item.indent + 1):
                depth -= 1
            else:
                break
        nested = False
        if depth:
            current = self.stack[depth - 1]
            nested = current.last.level < item.level or current.last.indent < item.indent - 1
            if not nested and not current.continues_with(item):
                depth -= 1
        if depth:
            self.take_tables()
        self.close(depth)
        if not depth:
            self.flush_tables()
        if nested or not depth:
            where = self.current_item() if depth else self.parent
            elem = etree.SubElement(where, f'{{{NS}}}list')
            elem.set('list-type', 'ordered' if item.ordered else 'unordered')
            if item.style != 'decimal':
                elem.set('style', f'list-style-type: {item.style}')
            self.stack.append(OpenList(item, elem))
        remove_indent(para)
        self.stack[-1].add(item, para)

    def add_other(self, child: _Element) -> None:
        if self.stack and child.tag == TABLE:
            self.tables.append(child)
            return
        if child.tag == PARAGRAPH and (indent := as_float(child.get('left-indent'))) > 0:
            # A paragraph indented as much as an item is part of that item
            for depth in range(len(self.stack), 0, -1):
                if 0 < self.stack[depth - 1].last.indent <= indent + 1:
                    self.close(depth)
                    self.take_tables()
                    remove_indent(child)
                    self.current_item().append(child)
                    return
        self.end()
        self.parent.append(child)


def ungrouped_children(elem: _Element) -> Iterator[_Element]:
    for child in elem:
        if child.tag in GROUPS:
            yield from ungrouped_children(child)
        else:
            yield child


def form_lists(doc: _Element) -> None:
    numbering = Numbering(doc)
    # The numbers of items depend on the preceding ones, so they are read in
    # document order
    items = {para: item for para in doc.iter(PARAGRAPH) if (item := numbering.item(para))}
    # The elements containing list items, looking past the groups
    parents: dict[_Element, None] = {}
    for para in items:
        parent = para.getparent()
        while parent is not None and parent.tag in GROUPS:
            parent = parent.getparent()
        assert parent is not None  # paragraphs are always in the body
        parents[parent] = None

    for parent in parents:
        builder = ListBuilder(parent)
        children = tuple(ungrouped_children(parent))
        del parent[:]
        for child in children:
            if item := items.get(child):
                builder.add_item(item, child)
            else:
                builder.add_other(child)
        builder.end()
