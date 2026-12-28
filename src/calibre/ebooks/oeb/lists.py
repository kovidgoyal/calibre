# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
The numbers and bullets of HTML lists, for output formats that have to create
them
"""

import re
from typing import TYPE_CHECKING

from calibre.ebooks.docx.footnotes import format_note_number
from calibre.ebooks.oeb.base import barename
from calibre.utils.cleantext import clean_xml_chars

if TYPE_CHECKING:
    from lxml.etree import _Element

    from calibre.ebooks.oeb.stylizer import Style, Stylizer

LIST_TAGS = frozenset({'ol', 'ul', 'menu', 'dir'})

# The number formats for list markers, as (levelnfc in RTF, name used by Word)
LIST_FORMATS = {
    'decimal': (0, 'decimal'),
    'upper-roman': (1, 'upperRoman'),
    'lower-roman': (2, 'lowerRoman'),
    'upper-alpha': (3, 'upperLetter'),
    'upper-latin': (3, 'upperLetter'),
    'lower-alpha': (4, 'lowerLetter'),
    'lower-latin': (4, 'lowerLetter'),
    'decimal-leading-zero': (22, 'decimalZero'),
}
BULLETS = {'disc': '\u2022', 'circle': '\u25e6', 'square': '\u25aa', 'disclosure-open': '\u25be', 'disclosure-closed': '\u25b8'}
# Longer custom markers are truncated
MAX_BULLET_LENGTH = 16
# Word displays numbers larger than about 31000 as zero
MAX_LIST_NUMBER = 30000


def css_string(value: str) -> str:
    # The text of a quoted CSS string
    def unescape(m: re.Match) -> str:
        if not m[1]:
            return m[2]
        code = int(m[1], 16)
        return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else '\ufffd'

    return re.sub(r'\\(?:([0-9a-fA-F]{1,6})\s?|(.))', unescape, value[1:-1])


def bullet_marker(list_style_type: str) -> str | None:
    """
    The marker of a list item that is not numbered, empty if it has no marker.
    None if the item is numbered.
    """
    if list_style_type.startswith(('"', "'")):
        # CSS escapes can create control characters, which are not allowed in XML
        return clean_xml_chars(css_string(list_style_type)).strip()[:MAX_BULLET_LENGTH]
    name = list_style_type.lower()
    return '' if name == 'none' else BULLETS.get(name)


def number_marker(list_style_type: str, number: int) -> str:
    word_name = LIST_FORMATS.get(list_style_type.lower(), LIST_FORMATS['decimal'])[1]
    # Only decimal numbers have no limits
    if number > MAX_LIST_NUMBER:
        return f'{number}.'
    return f'{format_note_number(number, word_name)}.'


def as_int(val: str | None, default: int) -> int:
    try:
        return int(val or '')
    except ValueError:
        return default


def is_numbered(style: Style) -> bool:
    # Only list items that are output are counted
    return style['display'] == 'list-item' and style['visibility'] != 'hidden'


class OpenList:
    # A list element that is being converted

    def __init__(self, elem: _Element, stylizer: Stylizer) -> None:
        self.step = 1
        self.number = 1
        assert isinstance(elem.tag, str)  # only elements are converted
        if barename(elem.tag) == 'ol':
            if elem.get('reversed') is not None:
                self.step = -1
                self.number = sum(1 for li in elem.iterchildren('{*}li') if is_numbered(stylizer.style(li)))
            self.number = as_int(elem.get('start'), self.number)

    def number_item(self, item: _Element) -> int:
        ans = as_int(item.get('value'), self.number)
        self.number = ans + self.step
        return ans
