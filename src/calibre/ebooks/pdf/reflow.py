#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

import os
import re
import sys
import unicodedata
from bisect import bisect_left
from html import escape
from itertools import accumulate
from operator import attrgetter
from typing import IO, TYPE_CHECKING, NamedTuple, cast

import regex
from lxml import etree

from calibre.ebooks.conversion.preprocess import repeated_hyphen_joins
from calibre.ebooks.pdf.bidi import fix_markup_line, has_rtl, is_predominantly_rtl, markup_to_text
from calibre.ebooks.txt.processor import cjk_chars, cjk_line_break_pat
from calibre.ptempfile import base_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Sequence
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.polish.toc import TOC
    from calibre.spell import DictionaryLocale
    from calibre.spell.dictionary import LoadedDictionary
    from calibre.utils.logging import Log

    type PageElement = Text | Image
    type FontMap = dict[str | None, Font]

# Global constants affecting formatting decisions

#### Pages/lines

# How many pages/lines to scan when finding header/footer automatically
PAGE_SCAN_COUNT = 20  # Arbitrary
LINE_SCAN_COUNT = 2  # Arbitrary

# A line at the top or bottom of pages containing the page number is a running
# head or foot if it has at most this many words, and the page number is found
# like that on at least this many pages, and this fraction of all pages
RUNNING_HEAD_MAX_WORDS = 12
RUNNING_HEAD_MIN_PAGES = 3
RUNNING_HEAD_MIN_FRACTION = 0.1
# A running head without a page number, such as the title of the book or
# chapter, is the same on pages at most this many apart, so that the left and
# right hand pages can have different running heads
REPEATED_HEAD_MAX_DISTANCE = 2

#### Hyphenation
# Marks where a line ending with a hyphen is joined to the next, until it is
# decided whether the hyphen splits a word or is part of it. This control
# character is never in the text, as clean_ascii_chars() removes them all from
# the output of pdftohtml, and, unlike some others, is not whitespace.
HYPHEN_JOIN = '\x01'
# Marks the join of a line that ends with a hyphen followed by spaces, as in
# the text of OCR programs. The spaces are removed for the decision, and put
# back if the hyphen is kept, as it is then a dash between words.
HYPHEN_SPACE_JOIN = '\x03'
HYPHEN_JOINS = '[' + HYPHEN_JOIN + HYPHEN_SPACE_JOIN + ']'
# A line that ends with a hyphen after a letter, and one that starts with a
# lowercase letter, can be the two parts of a word. Matches the whole word
# before the hyphen. Tried only at the start of each word, as otherwise it is
# very slow for long runs of letters, such as Chinese and Japanese paragraphs.
SPLIT_WORD_START = re.compile(r'(?<!\w)\w*[^\W\d_][-\u2010\u00ad]$')
# The start of a line that repeats the hyphen of a word wrapped at its hyphen, as in Polish
REPEATED_HYPHEN = re.compile(r'^((?:<[^>]*>)*)[-\u2010](?=[^\W\d_])')
# A hyphen after a letter at the end of a line, followed by spaces, as OCR
# programs output, see HYPHEN_SPACE_JOIN
HYPHEN_THEN_SPACE_AT_END = re.compile(r'[^\W\d_][-\u2010\u00ad]\s+$')
# The spaces after the last hyphen of the raw HTML of such a line, mixed with
# any markup, as in <i>kriau-</i> followed by a space
SPACE_AFTER_HYPHEN_IN_MARKUP = re.compile(r'(?<=[-\u2010\u00ad])(?:<[^>]*>|\s)*\s(?:<[^>]*>|\s)*$')
MARKUP_TAG = re.compile(r'<[^>]*>')
# The spaces at the end of the raw HTML of a line, mixed with any markup
SPACE_AT_END_OF_MARKUP = re.compile(r'(?:<[^>]*>| )* (?:<[^>]*>| )*$')
# Korean is written with spaces between words, even when it uses Chinese characters
HANGUL = regex.compile(r'\p{Hangul}')
# The start of Chinese or Japanese text, up to the first place its line can be
# broken, which is before or after almost any character
CJK_START = regex.compile(rf'[^\s{cjk_chars}]*[{cjk_chars}]')
# The most characters of space left at the end of a full line of Chinese or
# Japanese. More than one, as some punctuation cannot start or end a line, so
# is moved to the next one along with the character next to it.
CJK_LINE_END_CHARS = 3
# A soft hyphen is only a place where a word may be broken, so one at the end
# of a line is always removed
SOFT_HYPHEN = '\u00ad'
# The two parts of a word split at a hyphen, and any markup in between
SPLIT_WORD = re.compile(r'(\w+)([-\u2010\u00ad])((?:<[^>]*>)*)' + HYPHEN_JOINS + r'((?:<[^>]*>)*)(\w+)')
WORD = re.compile(r'\w+(?:[-\u2010]\w+)*')
# Every mark, with the parts of the word split there if they are words
SPLIT_WORD_AT_JOIN = re.compile(r'(\w+)?([-\u2010\u00ad])?((?:<[^>]*>)*)' + HYPHEN_JOINS + r'((?:<[^>]*>)*)(\w+)?')
# The hyphen before a mark, any markup in between, and the mark
HYPHEN_AT_JOIN = re.compile(r'([-\u2010\u00ad]?)((?:<[^>]*>)*)(' + HYPHEN_JOINS + ')')
# A spelling dictionary is used for words that are not found elsewhere in the
# document, if it recognises at least this fraction of the most common words of
# the document, as that means the document is in its language
DICTIONARY_MIN_RECOGNIZED = 0.8
# A word split over two lines that is in neither the document nor the
# dictionary, such as a name, is joined if another form of it, with an ending
# of at most this many letters more, is in the document, and the hyphenation
# rules of its language allow a break there. The other form shares the stem of
# the word, which is the word without this many letters, keeping at least one
# letter after the split, and of at least this many letters, so that short
# words are not taken for forms of longer ones.
OTHER_FORM_ENDING = 3
OTHER_FORM_MAX_EXTRA = 4
OTHER_FORM_MIN_STEM = 5
# The hyphenation library ignores the minimum number of letters before and
# after a break in hyphenation rules, so these are used instead, as most rules
# allow no break after the first letter or before the last two
HYPHENATION_MIN_BEFORE = 2
HYPHENATION_MIN_AFTER = 3
#### Large initial letters
# A large initial letter, or drop cap, is at least this many times the size
# of the text after it, which it is joined to without a space if it starts the
# first word, as in the "I" of "In", and with one if it is a word by itself, as
# in "I am". The space between them is not a guide, as it is the same in both
# cases, so the words of the document decide. Marks the join until then, and,
# like HYPHEN_JOIN, is never in the text and is not whitespace.
DROP_CAP_FACTOR = 2.0
INITIAL_JOIN = '\x02'
# The initial letter, any markup, and the rest of the first word
INITIAL_WORD = re.compile(r'(\w+)((?:<[^>]*>)*)' + INITIAL_JOIN + r'((?:<[^>]*>)*)(\w+)')
# Whole words, including those with apostrophes, such as Holmes’s
WHOLE_WORD = re.compile(r"\w+(?:['\u2019]\w+)*")
DICTIONARY_SAMPLE_WORDS = 500

# Number of character widths that two strings have to be apart,
# for them to be considered part of the same text fragment
# The problem is justified text where fragments can be widely spaced
# Was 0.5 but this forces just about anything to coalesce.
# It also means no columns will be found
COALESCE_FACTOR = 20.0

# Allow some dither of bottom of characters when checking if same line.
# The bottom of 1 line can overlap the top of the next by this amount
# and they are considered different lines.
# Pixels from the PDF file
BOTTOM_FACTOR = 2.0

# Where lines overlap, top of one to bottom of next should exceed
# the line height by this factor for them to be considered different.
HEIGHT_FACTOR = 1.5

# Fraction of text height that two strings' bottoms can differ by
# for them to be considered to be part of the same text fragment
LINE_FACTOR = 0.2

# Long words can force a new line (at a new page)
# although the end of the previous is < this percent.
# Needs to find whether 1st word of 2nd page would fit on
# the last line of previous rather than the length of the last line.
LAST_LINE_PERCENT = 60.0

# Pages can split early to avoid orphans.
# Allow a margin when deciding whether a page finishes early,
# and a page break should be put in the HTML.
ORPHAN_LINES = 5

# Fraction of the gap between lines to determine if setting the paragraph break
# is likely to be valid.  Somewhere between 1 and 2, probably nearer 2
PARA_FACTOR = 1.8

# Line and paragraph spacing are estimated only from the gaps between lines
# that are both in the body text font size, provided at least this fraction of
# all the gaps between lines are of that kind. Otherwise there are too few of
# them to be representative, so all gaps between lines are used.
BODY_LINE_SPACES_FRACTION = 0.25

# Gaps between lines within SAME_SPACE of the most common gap are part of the
# same spacing if they are at least this fraction as common
SPACING_BAND_FRACTION = 0.25

# The gaps in a spacing other than the line spacing must occur at least this
# many times to be the paragraph spacing, or the line spacing when they are
# smaller than the most common gaps
PARA_SPACE_MIN_COUNT = 3
# And at least this fraction as often as those in the line spacing, if larger
PARA_SPACE_MIN_FRACTION = 0.03
# Or this fraction, if smaller
SMALLER_LINE_SPACE_MIN_FRACTION = 0.1

# Multiplies the gap between paragraphs to determine if this is a section break
# not a paragraph break
SECTION_FACTOR = 1.3

# Text whose font is at least this much larger than the body text is set in a
# heading font. 1.1 = 110%
HEADING_FONT_FACTOR = 1.1

# A line no wider than this fraction of the widest text in its column is short
# enough to be a title rather than a line of wrapped prose. 0.7 = 70%
SHORT_TITLE_FACTOR = 0.7

# Multiplies the average line height when determining row height
# of a particular element to detect columns.
YFUZZ = 1.5

#### Columns
# A column gutter is found by looking for a vertical strip of the page that
# the text does not cross. A strip has to be free of text on all but this
# fraction of the rows of the page to count, so that a full width heading over
# a two column body does not hide the gutter below it.
COLUMN_CROSS_FACTOR = 0.15
# At least this many rows must have text on both sides of a strip, otherwise
# it is a margin or the indent of a block quote rather than a gutter
COLUMN_MIN_ROWS = 3
# Each column must hold at least this fraction of the text on the page, so
# that a narrow strip of text, such as the page numbers down the side of a
# table of contents, is not mistaken for a column
COLUMN_MIN_SHARE = 0.15
# A gutter has to be at least this many times the average height of the text
# wide, so that ordinary word spacing is never mistaken for one
COLUMN_MIN_GUTTER = 1.5
# A narrower gutter, down to this many times the average height of the text,
# and wider than this many average character widths, so that it is not a
# space, counts too, if the text on one side of it lines up along it on at
# least this fraction of the rows with text on both sides of it, as the text of
# a column does
COLUMN_MIN_NARROW_GUTTER = 0.6
COLUMN_NARROW_GUTTER_CHARS = 1.5
COLUMN_NARROW_GUTTER_ALIGNED = 0.6
# A column of prose puts this many characters on each of its rows. The cells
# of a table line up just as neatly but hold far less, and reading a table one
# column at a time would destroy it, so pages like that are left alone.
COLUMN_MIN_CHARS_PER_ROW = 15

# Left (and other) margins can waver.
# Plus or minus this
LEFT_WAVER = 2.0

# Amount left margin must be greater than right for text
# to be considered right aligned. 1.8 = 180%
RIGHT_FACTOR = 1.8

# Percentage amount left and right margins can differ
# and still be considered centered. 0.15 = 15%
CENTER_FACTOR = 0.15

# The end of a sentence or a label, but not leader dots, and text that is just
# numbers, such as page numbers
SENTENCE_END = re.compile(r'(?<![.\s])[.!?:][”’"\')\]]*\s*$')
_NUMBER = r'(?:(?:[a-z][-.])?\d+|(?=[ivxlcdm])m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3}))'
# The largest gap, in spaces, after the end of a sentence in justified text
SENTENCE_GAP = 4
NUMBERING = re.compile(rf'[\s(\[–—-]*{_NUMBER}(?:[\s/.,:–—-]+{_NUMBER})*[\s.)\]–—-]*', re.IGNORECASE)

# The bullet or number of a list item
LIST_LABEL = re.compile(r'\s*(?:[•◦‣▪●○■□–—*-]|\(?(?:\d+(?:\.\d+)*|[a-z]|[ivxlcdm]+)[.)])\s*', re.IGNORECASE)

# An entry in a table of contents, ending with leader dots and a page number
CONTENTS_ENTRY = re.compile(rf'(?:\.\s*){{3,}}{_NUMBER}\s*$', re.IGNORECASE)

# How near does text right need to be to right margin
# to be considered right aligned. 0.05 = 5%
RIGHT_FLOAT_FACTOR = 0.05

#### Indents and line spacing
# Paragraphs are indented by the most common left of the first lines of
# paragraphs, if there are at least this many of them, and they are at least
# this fraction of the lines with that left
FIRST_LINE_INDENT_MIN_COUNT = 5
FIRST_LINE_INDENT_MIN_FRACTION = 0.5
# The first line of a paragraph that continues onto the next line reaches at
# least this fraction of the way across the text on the page
FIRST_LINE_MIN_WIDTH_FRACTION = 0.8
# Text larger than the body, such as headings, wrapped onto at most this many
# lines is joined
WRAPPED_LARGE_TEXT_MAX_LINES = 3

# Fonts of code
MONOSPACE_FAMILY = re.compile(r'mono|courier|cmtt|consol|typewriter|nimbusmon', re.IGNORECASE)

# A left at which at least this many lines start is where lines are aligned,
# so long lines starting there are not centered
COMMON_LEFT_MIN_COUNT = 10

# How near must pixel values be to appear the same
SAME_SPACE = 3.0
SAME_INDENT = 2.0

# The largest move of a page to the side, as a fraction of its width, to bring its margin to that of the other pages
MAX_PAGE_SHIFT = 0.03
# A left or right with at least this many lines, and this fraction of the lines of a page, is an edge of the text
PAGE_EDGE_MIN_LINES = 3
PAGE_EDGE_MIN_FRACTION = 0.15
PAGE_EDGE_MIN_PAGE_LINES = 5
# One stray line at a left does not show the margin or the indent of a page, but this many lines do
PAGE_LEFT_MIN_LINES = 2
# Each side needs this many pages with a margin, because with fewer pages a moved page can set the margin of the side
PAGE_MIN_PAGES_PER_SIDE = 4
# The paragraph indent of a page is at most this fraction of its width to the right of its margin
PAGE_INDENT_MAX_FRACTION = 0.1
# The margins of the two sides must differ by more than this to tell swapped sides from a moved page
SWAPPED_SIDES_MIN_DIFFERENCE = 4 * SAME_INDENT


# Characters between the words of a title, including the non-breaking space and the Unicode hyphen
TITLE_SEPARATORS = frozenset(' \xa0-\u2010')
# Apostrophes within a word, as in L’ÉTRANGER or М’ЯТА. U+02BC is a letter to str.isalpha().
TITLE_APOSTROPHES = frozenset("'\u2019\u02bc")


def is_cased_title(text: str) -> bool:
    """
    Is the text only words of letters that have capital and small forms,
    separated by spaces and hyphens? Scripts without capital letters, such as
    Chinese or Hebrew, are excluded, as a centered line in them is often a line
    of a poem. Combining marks are allowed, for decomposed letters.
    """
    text = text.strip()
    has_letter = False
    for i, c in enumerate(text):
        if c in TITLE_APOSTROPHES:
            # Only within a word, not as a quotation mark around it
            if not (0 < i < len(text) - 1 and is_letter_or_mark(text[i - 1]) and text[i + 1].isalpha()):
                return False
        elif c.isalpha():
            if not (c.isupper() or c.islower()):
                return False
            has_letter = True
        elif c not in TITLE_SEPARATORS and not unicodedata.category(c).startswith('M'):
            return False
    return has_letter


def is_letter_or_mark(c: str) -> bool:
    return c.isalpha() or unicodedata.category(c).startswith('M')


def is_capitals(text: str) -> bool:
    """
    Is the text a cased title in capital letters? The German sharp s has no
    common capital form, so it can stay small.
    """
    return is_cased_title(text) and any(c.isupper() for c in text) and not any(c.islower() and c != 'ß' for c in text)


def float_attrs(elem: _Element, *names: str) -> map[float]:
    "The values of the specified attributes, which pdftohtml always outputs, as floats"
    return map(float, cast('Iterator[str]', map(elem.get, names)))


def adjacent_quotes(first_string: str, second_string: str) -> bool:
    """Does one string end with a closing quote and the next start with an opening quote?"""

    # Find last non-space char in first string
    lchar = re.match(r'.*([^ ])\s*$', first_string)
    last_char = ' '  # Nothing interesting
    if lchar is not None:
        last_char = lchar.group(1)  # Final non-space char

    # Find first non-space char in second string
    fchar = re.match(r'\s*([^ ])', second_string)
    first_char = ' '  # Nothing interesting
    if fchar is not None:
        first_char = fchar.group(1)  # First non-space char

    return bool((last_char == '"' and first_char == '"') or (last_char == '’' and first_char == '‘') or (last_char == '”' and first_char == '“'))


def joins_without_space(first_string: str, second_string: str) -> bool:
    """Are these two lines of Chinese or Japanese, which are written without spaces between words?"""
    return (
        cjk_line_break_pat.search(first_string.rstrip(' ')[-1:] + '\n' + second_string[:1]) is not None
        and HANGUL.search(first_string) is None
        and HANGUL.search(second_string) is None
    )


def first_word_length(text: str) -> int:
    """The number of characters that must fit at the end of a line for the start of text to be on it, zero if not known"""
    cjk = CJK_START.match(text)
    if cjk is not None and HANGUL.search(text) is None:
        return max(CJK_LINE_END_CHARS, len(cjk.group()))
    word = re.match(r'^([^ ]+)\s', text)
    return 0 if word is None else len(word.group(1))


def resolve_hyphen_joins(text: str, keep: Sequence[bool]) -> str:
    # Remove each HYPHEN_JOIN or HYPHEN_SPACE_JOIN mark in text, and the
    # hyphen before it unless the next of keep is True. Hyphens are kept for
    # marks beyond keep. A kept hyphen gets back the space that followed it.
    decisions = iter(keep)

    def sub(m: re.Match[str]) -> str:
        if not next(decisions, True):
            return m.group(2)
        return m.group(1) + m.group(2) + (' ' if m.group(3) == HYPHEN_SPACE_JOIN else '')

    return HYPHEN_AT_JOIN.sub(sub, text)


def find_all(text: str, sub: str) -> Iterator[int]:
    # The positions of all occurrences of sub in text
    i = text.find(sub)
    while i > -1:
        yield i
        i = text.find(sub, i + len(sub))


def replace_in_order(text: str, sub: str, replacements: Sequence[str]) -> str:
    # Replace each occurrence of sub in text with the next of replacements
    parts = text.split(sub)
    ans = [parts[0]]
    for part, replacement in zip(parts[1:], replacements):
        ans.append(replacement)
        ans.append(part)
    return ''.join(ans)


class SpacingBand(NamedTuple):
    bottom: float  # The smallest gap in the band
    peak: float  # The most common gap
    top: float  # The largest gap in the band
    count: int  # The number of gaps in the band


def spacing_band(spaces: dict[float, int]) -> SpacingBand:
    """
    A spacing is not a single value, as rounding and inline text in other
    fonts spread it over a few nearby values, e.g. 18, 19 and 20. The band
    is the most common gap (the smaller of equally common ones) and the gaps
    close to it that are common enough to be part of the same spacing.
    """
    peak = max(spaces, key=lambda s: (spaces[s], -s))
    minimum = SPACING_BAND_FRACTION * spaces[peak]
    members = [s for s, c in spaces.items() if abs(s - peak) <= SAME_SPACE and c >= minimum]
    return SpacingBand(min(members), peak, max(members), sum(spaces[s] for s in members))


def line_and_para_space(spaces: dict[float, int]) -> tuple[float, float]:
    """
    The line and paragraph spacing from the numbers of times each gap between
    the tops of consecutive lines occurs.

    The most common spacing is usually the line spacing, and the most common
    one outside it the paragraph spacing. But with many short paragraphs the
    most common is the paragraph spacing, so the smaller of the two is the
    line spacing. The line spacing is the largest gap in its band, as it is
    the limit for joining lines. The paragraph spacing is the most common gap
    in its band, as it is multiplied up to find gaps that are larger than
    usual between paragraphs.
    """
    line_space: float = 0
    para_space: float = 0
    if spaces:
        line = spacing_band(spaces)
        line_space = line.top
        # Gaps up to the limit for joining lines are not paragraph gaps, even
        # if not in the line spacing band, as when lines with inline text in
        # another font are spaced differently
        others = {s: c for s, c in spaces.items() if s < line.bottom - SAME_SPACE or s > line.top * (1 + LINE_FACTOR)}
        if others:
            other: SpacingBand | None = spacing_band(others)
            if other.peak < line.peak:
                if other.count >= max(PARA_SPACE_MIN_COUNT, SMALLER_LINE_SPACE_MIN_FRACTION * line.count):
                    # Paragraphs are not closer together than lines, so this
                    # is the line spacing, though less common, as when most
                    # paragraphs are a single line
                    line_space, para_space = other.top, line.peak
                else:
                    # Too rare, so look for the paragraph spacing above
                    others = {s: c for s, c in others.items() if s > line.peak}
                    other = spacing_band(others) if others else None
            # Rarer than this, it is not paragraph spacing, as when paragraphs
            # are indented rather than spaced
            if not para_space and other is not None and other.count >= max(PARA_SPACE_MIN_COUNT, PARA_SPACE_MIN_FRACTION * line.count):
                para_space = other.peak
    # Some docs have no great distinction for paragraphs. Limit the size of
    # the gap, or section breaks are not found.
    max_para_space = round(line_space * PARA_FACTOR)
    if not para_space or para_space > max_para_space:
        para_space = max_para_space
    return line_space, para_space


class Font:
    def __init__(self, spec: _Element) -> None:
        self.id = spec.get('id')
        self.size = float(cast('str', spec.get('size')))  # pdftohtml always outputs size
        self.size_em = 0.0
        self.color = spec.get('color')
        self.family = spec.get('family')
        self.monospace = MONOSPACE_FAMILY.search(self.family or '') is not None


class Element:
    # Only used by the unimplemented region detection code
    idx: int
    indent_fraction: float
    width_fraction: float
    top_gap_ratio: float | None

    def __init__(self) -> None:
        self.id: int = 0
        self.starts_block = None
        self.block_style = None

    def __eq__(self, other: object) -> bool:
        # Elements are only ever compared with other Elements
        return self.id == cast('Element', other).id

    def __hash__(self) -> int:
        return hash(self.id)


class DocStats:
    def __init__(self) -> None:
        self.top: float = 0
        self.bottom: float = 0
        self.left_min_odd: float = 0
        self.left_min_even: float = 0
        self.right: float = 0
        self.line_space: float = 0
        self.para_space: float = 0
        self.indent_min_odd: float = 0
        self.indent_min_even: float = 0
        self.font_size: float = 0
        self.margin_px: float = 0.0
        self.left_max_odd: float = 0
        self.left_max_even: float = 0
        self.indent_max_odd: float = 0
        self.indent_max_even: float = 0
        # Whether most text is in a monospaced font
        self.monospace_body = False
        # Lefts at which many lines start, such as of code or list items
        self.common_lefts_odd: list[float] = []
        self.common_lefts_even: list[float] = []


class Image(Element):
    def __init__(self, img: _Element, page_width: float, page_height: float, opts: Values, log: Log, idc: Iterator[int]) -> None:
        Element.__init__(self)
        self.opts, self.log = opts, log
        self.id = next(idc)
        self.top, self.left, self.width, self.height = float_attrs(img, 'top', 'left', 'width', 'height')
        self.page_width, self.page_height = page_width, page_height
        self.src = img.get('src')
        self.bottom = self.top + self.height
        self.right = self.left + self.width
        # Check for alignment done later
        self.align = 'L'

    def to_html(self) -> str:
        # The size of the image in the PDF is in the units of the PDF page, so
        # it is only meaningful relative to the width of the page. Fixing both
        # the width and height distorts the image when the reader has to shrink
        # it to fit the screen, so limit only the width and let the height
        # follow from the aspect ratio of the image. Images that take up a
        # large part of the page are allowed to fill the width of the screen,
        # as otherwise an image filling the height of a landscape page would
        # come out tiny.
        percent = 100
        if self.page_width > 0 and self.page_height > 0 and self.width < self.page_width / 2 and self.height < self.page_height / 2:
            percent = max(1, round(100 * self.width / self.page_width))
        return f'<img src="{self.src}" alt="" style="max-width:{percent}%"/>'

    def dump(self, f: IO[str]) -> None:
        f.write(self.to_html())
        f.write('\n')


class Text(Element):
    def __init__(self, text: _Element, font_map: FontMap, opts: Values, log: Log, idc: Iterator[int]) -> None:
        Element.__init__(self)
        self.id = next(idc)
        self.opts, self.log = opts, log
        self.font_map = font_map
        self.top: float
        self.left: float
        self.width: float
        self.height: float
        self.top, self.left, self.width, self.height = map(round, float_attrs(text, 'top', 'left', 'width', 'height'))
        # This does nothing, as expected,
        # but somewhere left (at least) is changed sometimes to not .0
        if self.left != round(self.left):
            self.left = round(self.left)
        self.bottom: float = self.top + self.height
        self.right: float = self.left + self.width
        self.tag = 'p'  # Normal paragraph <p...>
        # Where in the reading order of the page this is, as a (band, column)
        # pair, counted so that sorting by it gives reading order. See
        # Page.find_columns(), single column pages leave every text at (0, 0).
        self.column = (0, 0)
        self.indented = 0
        self.margin_left = 0  # Normal margins
        self.margin_right = 0  # Normal margins
        # When joining lines for a paragraph, remember position of last line joined
        self.last_left: float = self.left
        self.last_right: float = self.right
        # Where the lines after the first of a list item start, that is after
        # its bullet or number, if the text is a list item
        self.hanging_left: float | None = None
        # Remember the length of this line if it is merged into a paragraph
        self.final_width: float = self.width
        # Align = Left, Right, Center, Justified.  Default L
        self.align = 'L'
        # Should there be extra space before/after paragraph?
        self.blank_line_before = 0
        self.blank_line_after = 0
        # Number of lines joined into this text
        self.line_count = 1

        self.font: Font
        if self.font_map:
            self.font = self.font_map[text.get('font')]
            self.font_size = self.font.size
            self.font_size_em = self.font.size_em
            self.color = self.font.color
            self.font_family = self.font.family
        else:
            self.font = cast('Font', {})
            self.font_size = 0.0
            self.font_size_em = 0.0
            # self.color = 0
        # Whether all the text is in a monospaced font, such as code
        self.monospace: bool = bool(self.font_map) and self.font.monospace
        # Font size of the start of the text, font_size_em becomes the largest
        # size when texts are coalesced
        self.start_font_size_em = self.font_size_em

        text.tail = ''
        self.text_as_string = etree.tostring(text, method='text', encoding='unicode')
        self.raw = escape(text.text) if text.text else ''
        for x in text.iterchildren():
            self.raw += etree.tostring(x, method='xml', encoding='unicode')
        self.set_av_char_width()

    @property
    def is_empty(self) -> bool:
        # There is nothing in this Text
        return not self.raw

    @property
    def is_spaces(self) -> bool:
        # There are only spaces in this Text
        return bool(self.raw) and (
            re.match(r'^\s+$', self.raw) is not None
            or re.match(r'^\s*<i>\s*</i>\s*$', self.raw) is not None
            or re.match(r'^\s*<b>\s*</b>\s*$', self.raw) is not None
        )

    def set_av_char_width(self) -> None:
        self.average_character_width = max(0.1, self.width / max(1, len(self.text_as_string)))  # Ensure never zero

    def coalesce(
        self,
        other: Text,
        page_number: int,
        left_margin: float,
        right_margin: float,
        same_line: bool = False,
        next_column: bool = False,
        in_column: bool = False,
    ) -> None:
        if self.opts.verbose > 2:
            self.log.debug(f'Coalescing {self.text_as_string!r} with {other.text_as_string!r} on page {page_number}')
        if same_line and self.hanging_left is None and LIST_LABEL.fullmatch(self.text_as_string) is not None:
            self.hanging_left = other.left
        # The other text starts further left than this one ends, so is on
        # the next line, or it is at the top of the next column
        next_line = other.left < self.right or next_column
        # Parts of a line that are joined as one line, as next to a large
        # initial letter, but are on the next line, start back to the left
        # and end no further right, unlike overlapping parts of a line
        wraps = other.left < self.right and other.right <= self.right + SAME_INDENT
        # This is a large initial letter, followed by the rest of its line
        initial = (
            same_line
            and not next_line
            and 0 < len(self.text_as_string.strip()) <= 2
            and self.text_as_string[-1:].isalpha()
            and other.text_as_string[:1].isalpha()
            and 0 < other.font_size
            and self.font_size >= DROP_CAP_FACTOR * other.font_size
        )
        # Need to work out how to decide this
        # For elements of the same line, is there a space between?
        has_float = ''
        # Spaces are narrow, so a_c_w/3
        # Or assume any gap = a space?
        if not next_column and (self.top <= other.top and self.bottom >= other.bottom) and abs(other.left - self.right) < 2.0:
            # and abs(other.left - self.right) < self.average_character_width / 3.0:
            has_gap = 0
        elif next_line:
            has_gap = 1  # Coalescing different lines. 1 space
            if joins_without_space(self.text_as_string, other.text_as_string):
                has_gap = 0
                if self.text_as_string.endswith(' '):
                    self.text_as_string = self.text_as_string.rstrip(' ')
                    self.raw = SPACE_AT_END_OF_MARKUP.sub(lambda m: ''.join(MARKUP_TAG.findall(m.group())), self.raw)
        else:  # Multiple texts on same line
            has_gap = round(0.5 + abs(other.left - self.right) / self.average_character_width)
        if initial:
            has_gap = 0  # Decided later, see INITIAL_JOIN

        # Allow for super or subscript.  These probably have lower heights
        # In this case, don't use their top/bottom
        if not next_line:
            # Same line
            self.line_count += other.line_count - 1
            if self.top > other.top:
                pass
            elif self.bottom < other.bottom:
                pass
            if self.height >= other.height:
                self.top = min(self.top, other.top)
                self.bottom = max(self.bottom, other.bottom)
            else:
                self.top = other.top
                self.bottom = other.bottom
        else:
            self.line_count += other.line_count
            self.top = min(self.top, other.top)
            self.bottom = max(self.bottom, other.bottom)

        # final_width, last_left and last_right are the width and position
        # of the final line of the text
        if same_line:
            self.last_right = max(self.last_right, other.right)
        else:
            self.last_left, self.last_right = other.last_left, other.last_right
        self.final_width = self.last_right - self.last_left
        self.left = min(self.left, other.left)
        self.right = max(self.right, other.right)
        self.width += other.width
        self.height = self.bottom - self.top
        # Need to check for </span> <span... as well
        # This test does not work in its present form
        # The matches can lose data, so force test to fail
        if False and (  # ruff: ignore[expr-and-false]
            self.font_size_em == other.font_size_em
            and self.font.id == other.font.id
            and self.raw.startswith(r'<span style="font-size:')
            and other.raw.startswith(r'<span style="font-size:')
        ):
            # We have the same class, so merge
            m_self = re.match(r'^(.+)</span>$', self.raw)
            m_other = re.match(r'^<span style="font-size:.+em">(.+</span>)$', other.raw)
            if m_self and m_other:
                self.raw = m_self.group(1)
                other.raw = m_other.group(1)
        elif self.font_size_em not in {other.font_size_em, 1.0}:
            if not self.raw.startswith(r'<span'):
                self.raw = f'<span style="font-size:{self.font_size_em!s}em">{self.raw}</span>'
            # Try to allow for a very large initial character
            elif len(self.text_as_string) <= 2 and self.font_size_em >= other.font_size_em * 2.0:
                # Insert 'float: left' etc. into current font info
                # Unfortunately, processing to generate the .epub file changes things.
                # The line height gets set to the same as other parts of the file
                # and the font size is reduced.
                # These need to be fixed manually.
                m_self = re.match(r'^(.+em">)(.+)$', self.raw)
                assert m_self is not None
                self.raw = m_self.group(1) + '<span style="float:left"><span style="line-height:0.5">' + m_self.group(2) + '</span></span>'

        self.font_size = max(self.font_size, other.font_size)
        self.font_size_em = max(self.font_size_em, other.font_size_em)
        self.monospace = self.monospace and other.monospace
        self.font = other.font
        # The text of OCR programs can have spaces after the hyphen at the end
        # of a line, see HYPHEN_SPACE_JOIN
        spaced_hyphen = (not same_line or wraps) and other.text_as_string[:1].islower() and HYPHEN_THEN_SPACE_AT_END.search(self.text_as_string) is not None
        if spaced_hyphen:
            self.text_as_string = self.text_as_string.rstrip()
            self.raw = SPACE_AFTER_HYPHEN_IN_MARKUP.sub(lambda m: ''.join(MARKUP_TAG.findall(m.group())), self.raw)
        if has_gap > 0:
            if has_gap < 3:  # Small number of spaces = 1 space
                if not (
                    self.text_as_string.endswith(' ')
                    or self.text_as_string.endswith(('-', '\u2010', SOFT_HYPHEN))
                    or other.text_as_string.startswith(' ')
                    or other.text_as_string.startswith('-')
                ):
                    has_gap = 1
                else:
                    has_gap = 0
            # Float right if the text ends around the right margin,
            # and there are no long groups of spaces earlier in the line
            # as that probably means justified text. Nor after the end of a
            # sentence or a label followed by words rather than numbers, as
            # justification often widens the space after a sentence enough
            # for it to be a separate fragment.
            # Nor in a column of a page split into columns, as justifying its
            # narrow lines leaves wide spaces, and the last column reaches the
            # right margin of the page.
            elif (
                not in_column
                and '   ' not in self.text_as_string
                and other.right > right_margin - right_margin * RIGHT_FLOAT_FACTOR
                and not (has_gap <= SENTENCE_GAP and SENTENCE_END.search(self.text_as_string) is not None and NUMBERING.fullmatch(other.text_as_string) is None)
            ):
                has_float = '<span style="float:right">'
                has_gap = 1
                # else leave has_gap
            old_float = re.match(r'^(.*)(<span style="float:right">.*)</span>\s*$', self.raw)
            if old_float:
                # There is already a float as parts of a line are near the right.
                # Remove the </span> and put it after this part
                r1 = old_float.group(1)
                r2 = old_float.group(2)
                if not r1:
                    r1 = ''
                if not r2:
                    r2 = ''
                self.raw = r1 + r2
                has_float = ' '  # Empty, but True
            # Insert multiple spaces
            while has_gap > 0:
                self.text_as_string += ' '
                self.raw += ' '
                self.width += self.average_character_width
                # self.final_width += self.average_character_width
                has_gap -= 1

        # A word split over two lines at a hyphen, or a hyphenated word
        # wrapped at its hyphen, is decided once all the text is known. Lines
        # next to a large initial letter are joined as parts of its line, but
        # each starts back at the left.
        line_end = SPLIT_WORD_START.search(self.text_as_string) if not same_line or wraps else None
        if (
            line_end is not None
            and (repeated := REPEATED_HYPHEN.match(other.text_as_string)) is not None
            and repeated_hyphen_joins(line_end.group(), other.text_as_string[repeated.end() :])
        ):
            # A hyphenated word wrapped at its hyphen, with the hyphen repeated
            # on the next line, keeps one hyphen. Otherwise, such as before
            # dialogue, the dash stays.
            raw, n = REPEATED_HYPHEN.subn(r'\1', other.raw, count=1)
            if n:
                other.raw = raw
                other.text_as_string = repeated.group(1) + other.text_as_string[repeated.end() :]
                line_end = None
        split_word = line_end is not None and other.text_as_string[:1].islower()
        hyphen_join = HYPHEN_SPACE_JOIN if spaced_hyphen else HYPHEN_JOIN
        if split_word:
            self.text_as_string += hyphen_join
        elif spaced_hyphen:
            self.text_as_string += ' '
        elif initial:
            self.text_as_string += INITIAL_JOIN
        self.text_as_string += other.text_as_string
        # self.width += other.width

        # Try to merge href where there are 2 for the same place
        # Beware multiple hrefs on the same line, but for different places
        # e.g.
        # self.raw = '<a href="index.html#2">T</a>'
        # other.raw = '<span style="font-size:0.7em"><a href="index.html#2">ITLE</a></span>'
        # becomes '<a href="index.html#2">T<span style="font-size:0.7em">ITLE</span></a>'
        # Are there problems if self.raw does not end </a>?
        # Note that the 2 parts could have different font sizes
        matchObj = re.match(r'^([^<]*)(<span[^>]*>)*(<a href[^>]+>)(.*)</a>(</span>)*(\s*)$', self.raw)
        if matchObj is not None:
            otherObj = re.match(r'^([^<]*)(<span[^>]*>)*(<a href[^>]+>)(.*)(</a>)(</span>)*(.*)$', other.raw)
            # There is another href, but is it for the same place?
            if otherObj is not None and matchObj.group(3) == otherObj.group(3):
                m2 = matchObj.group(2)
                if m2 is None:
                    m2 = ''
                m5 = matchObj.group(5)
                if m5 is None:
                    m5 = ''
                o2 = otherObj.group(2)
                if o2 is None:
                    o2 = ''
                o6 = otherObj.group(6)
                if o6 is None:
                    o6 = ''
                # Remove the other <a...> stuff and put the </a> last
                other.raw = otherObj.group(1) + o2 + otherObj.group(4) + o6 + otherObj.group(5) + otherObj.group(7)
                # Move the <span... after the <a... and remove the </a>
                self.raw = matchObj.group(1) + matchObj.group(3) + m2 + matchObj.group(4) + m5 + matchObj.group(6)
        # This needs more work
        # if sub_super < 0:
        #     other.raw = '<sup>' + other.raw + '</sup>'
        # elif sub_super > 0:
        #     other.raw = '<sub>' + other.raw + '</sub>'

        if has_float:
            self.raw += has_float
        if split_word:
            self.raw += hyphen_join
        elif spaced_hyphen:
            self.raw += ' '
        elif initial:
            self.raw += INITIAL_JOIN
        self.raw += other.raw
        if has_float:
            self.raw += '</span>'
        self.set_av_char_width()
        # self.last_left = other.left

    def convert_visual_order_to_logical(self) -> None:
        # pdftohtml outputs the text of a line in visual order, that is, in the
        # order the glyphs are painted from left to right, which means
        # right-to-left text comes out of it with its letters backwards. This
        # must only be called once the fragments of a line have been joined, so
        # that the whole line is reordered in one go.
        if not has_rtl(self.raw):
            return
        self.raw = fix_markup_line(self.raw)
        self.text_as_string = markup_to_text(self.raw)
        self.set_av_char_width()

    def to_html(self) -> str:
        return self.raw

    def dump(self, f: IO[str]) -> None:
        f.write(f'T top={self.top}, left={self.left}, width={self.width}, height={self.height}: ')
        f.write(self.to_html())
        f.write('\n')


class Paragraph(Text):
    def __init__(self, text: _Element, font_map: FontMap, opts: Values, log: Log, idc: Iterator[int]) -> None:
        Element.__init__(self)
        self.id = next(idc)
        self.opts, self.log = opts, log
        self.font_map = font_map
        self.top, self.left, self.width, self.height = float_attrs(text, 'top', 'left', 'width', 'height')
        self.bottom = self.top + self.height
        self.right = self.left + self.width
        self.font: Font
        if self.font_map:
            self.font = self.font_map[text.get('font')]
            self.font_size = self.font.size
            self.color = self.font.color
            self.font_family = self.font.family
        else:
            self.font = cast('Font', {})
            self.font_size = 0
            # self.color = 0

        text.tail = ''
        self.text_as_string = etree.tostring(text, method='text', encoding='unicode')
        self.raw = escape(text.text) if text.text else ''
        for x in text.iterchildren():
            self.raw += etree.tostring(x, method='xml', encoding='unicode')
        self.set_av_char_width()

    def to_html(self) -> str:
        return self.raw

    def dump(self, f: IO[str]) -> None:
        f.write(f'P top={self.top}, left={self.left}, width={self.width}, height={self.height}: ')
        f.write(self.to_html())
        f.write('\n')


class FontSizeStats(dict[float, float]):
    def __init__(self, stats: dict[float, float]) -> None:
        total = float(sum(stats.values()))
        self.most_common_size, self.chars_at_most_common_size = -1, 0

        for sz, chars in stats.items():
            if chars >= self.chars_at_most_common_size:
                self.most_common_size, self.chars_at_most_common_size = sz, chars
            self[sz] = chars / total


class Interval:
    def __init__(self, left: float, right: float) -> None:
        self.left, self.right = left, right
        self.width = right - left

    def intersection(self, other: Interval) -> Interval:
        left = max(self.left, other.left)
        right = min(self.right, other.right)
        return Interval(left, right)

    def centered_in(self, parent: Interval) -> bool:
        left = abs(self.left - parent.left)
        right = abs(self.right - parent.right)
        return abs(left - right) < 3

    def __nonzero__(self) -> bool:
        return self.width > 0

    def __eq__(self, other: object) -> bool:
        # Intervals are only ever compared with other Intervals
        other = cast('Interval', other)
        return self.left == other.left and self.right == other.right

    def __hash__(self) -> int:
        return hash(f'({self.left:f},{self.right:f})')


class Column:
    # A column contains an element if the element bulges out to
    # the left or the right by at most HFUZZ*col width.
    HFUZZ = 0.2

    def __init__(self) -> None:
        self.left: float = 0
        self.right: float = 0
        self.top: float = 0
        self.bottom: float = 0
        self.left = self.right = self.top = self.bottom = 0
        self.width: float = 0
        self.height: float = 0
        self.width = self.height = 0
        self.elements: list[PageElement] = []
        self.average_line_separation: float = 0

    def add(self, elem: PageElement) -> None:
        if elem in self.elements:
            return
        self.elements.append(elem)
        self._post_add()

    def prepend(self, elem: PageElement) -> None:
        if elem in self.elements:
            return
        self.elements.insert(0, elem)
        self._post_add()

    def _post_add(self) -> None:
        self.elements.sort(key=attrgetter('bottom'))
        self.top = self.elements[0].top
        self.bottom = self.elements[-1].bottom
        self.left, self.right = sys.maxsize, 0
        for x in self:
            self.left = min(self.left, x.left)
            self.right = max(self.right, x.right)
        self.width, self.height = self.right - self.left, self.bottom - self.top

    def __iter__(self) -> Iterator[PageElement]:
        yield from self.elements

    def __len__(self) -> int:
        return len(self.elements)

    def contains(self, elem: PageElement) -> bool:
        return elem.left > self.left - self.HFUZZ * self.width and elem.right < self.right + self.HFUZZ * self.width

    def collect_stats(self) -> None:
        if len(self.elements) > 1:
            gaps = [self.elements[i + 1].top - self.elements[i].bottom for i in range(len(self.elements) - 1)]
            self.average_line_separation = sum(gaps) / len(gaps)
        for i, elem in enumerate(self.elements):
            left_margin = elem.left - self.left
            elem.indent_fraction = left_margin / self.width
            elem.width_fraction = elem.width / self.width
            if i == 0 or self.average_line_separation == 0:
                elem.top_gap_ratio = None
            else:
                elem.top_gap_ratio = (self.elements[i - 1].bottom - elem.top) / self.average_line_separation

    def dump(self, f: IO[str], num: int) -> None:
        f.write(f'******** Column {num}\n\n')
        for elem in self.elements:
            elem.dump(f)


class Box(list[Text | Image | int]):
    def __init__(self, type: str = 'p') -> None:
        self.tag = type

    def to_html(self) -> list[str]:
        ans = [f'<{self.tag}>']
        for elem in self:
            if isinstance(elem, int):
                ans.append(f'<a name="page_{elem}"/>')
            else:
                ans.append(elem.to_html() + ' ')
        ans.append(f'</{self.tag}>')
        return ans


class ImageBox(Box):
    def __init__(self, img: Image) -> None:
        Box.__init__(self)
        self.img = img

    def to_html(self) -> list[str]:
        ans = ['<div style="text-align:center">']
        ans.append(self.img.to_html())
        if len(self) > 0:
            ans.append('<br/>')
            for elem in self:
                if isinstance(elem, int):
                    ans.append(f'<a name="page_{elem}"/>')
                else:
                    ans.append(elem.to_html() + ' ')
        ans.append('</div>')
        return ans


class Region:
    def __init__(self, opts: Values, log: Log) -> None:
        self.opts, self.log = opts, log
        self.columns: list[Column] = []
        self.top = self.bottom = self.left = self.right = self.width = self.height = 0

    def add(self, columns: list[Column]) -> None:
        if not self.columns:
            for x in sorted(columns, key=attrgetter('left')):
                self.columns.append(x)
        else:
            for i in range(len(columns)):
                for elem in columns[i]:
                    self.columns[i].add(elem)

    def contains(self, columns: list[Column]) -> bool:
        # TODO: handle unbalanced columns
        if not self.columns:
            return True
        if len(columns) != len(self.columns):
            return False
        for i in range(len(columns)):
            c1, c2 = self.columns[i], columns[i]
            x1 = Interval(c1.left, c1.right)
            x2 = Interval(c2.left, c2.right)
            intersection = x1.intersection(x2)
            base = min(x1.width, x2.width)
            if intersection.width / base < 0.6:
                return False
        return True

    @property
    def is_empty(self) -> bool:
        return len(self.columns) == 0

    @property
    def line_count(self) -> int:
        max_lines = 0
        for c in self.columns:
            max_lines = max(max_lines, len(c))
        return max_lines

    @property
    def is_small(self) -> bool:
        return self.line_count < 3

    def absorb(self, singleton: Region) -> None:

        def most_suitable_column(elem: PageElement) -> Column:
            mc: Column | None = None
            mw: float = 0
            for c in self.columns:
                i = Interval(c.left, c.right)
                e = Interval(elem.left, elem.right)
                w = i.intersection(e).width
                if w > mw:
                    mc, mw = c, w
            if mc is None:
                self.log.warn('No suitable column for singleton', elem.to_html())
                mc = self.columns[0]
            return mc

        for c in singleton.columns:
            for elem in c:
                col = most_suitable_column(elem)
                if self.opts.verbose > 3:
                    idx = self.columns.index(col)
                    self.log.debug(f'Absorbing singleton {elem.to_html()} into column', idx)
                col.add(elem)

    def collect_stats(self) -> None:
        for column in self.columns:
            column.collect_stats()
        self.average_line_separation = sum(x.average_line_separation for x in self.columns) / float(len(self.columns))

    def __iter__(self) -> Iterator[Column]:
        yield from self.columns

    def absorb_regions(self, regions: Iterable[Region], at: str) -> None:
        for region in regions:
            self.absorb_region(region, at)

    def absorb_region(self, region: Region, at: str) -> None:
        if len(region.columns) <= len(self.columns):
            for i in range(len(region.columns)):
                src, dest = region.columns[i], self.columns[i]
                src_elems: Iterable[PageElement] = src
                if at != 'bottom':
                    src_elems = reversed(list(iter(src)))
                for elem in src_elems:
                    func = dest.add if at == 'bottom' else dest.prepend
                    func(elem)

        else:
            col_map: dict[int, int] = {}
            for i, col in enumerate(region.columns):
                max_overlap: float = 0
                max_overlap_index = 0
                for j, dcol in enumerate(self.columns):
                    sint = Interval(col.left, col.right)
                    dint = Interval(dcol.left, dcol.right)
                    width = sint.intersection(dint).width
                    if width > max_overlap:
                        max_overlap = width
                        max_overlap_index = j
                col_map[i] = max_overlap_index
            num_lines = max(map(len, region.columns))
            if at == 'bottom':
                lines = range(num_lines)
            else:
                lines = range(num_lines - 1, -1, -1)
            for i in lines:
                for j, src in enumerate(region.columns):
                    dest = self.columns[col_map[j]]
                    if i < len(src):
                        func = dest.add if at == 'bottom' else dest.prepend
                        func(src.elements[i])

    def dump(self, f: IO[str]) -> None:
        f.write('############################################################\n')
        f.write(f'########## Region ({len(self.columns)} columns) ###############\n')
        f.write('############################################################\n\n')
        for i, col in enumerate(self.columns):
            col.dump(f, i)

    def linearize(self) -> None:
        self.elements: list[PageElement] = []
        for x in self.columns:
            self.elements.extend(x)
        self.boxes: list[Box] = [Box()]
        for i, elem in enumerate(self.elements):
            if isinstance(elem, Image):
                self.boxes.append(ImageBox(elem))
                img = Interval(elem.left, elem.right)
                for j in range(i + 1, len(self.elements)):
                    t = self.elements[j]
                    if not isinstance(t, Text):
                        break
                    ti = Interval(t.left, t.right)
                    if not ti.centered_in(img):
                        break
                    self.boxes[-1].append(t)
                self.boxes.append(Box())
            else:
                is_indented = False
                if i + 1 < len(self.elements):
                    indent_diff = elem.indent_fraction - self.elements[i + 1].indent_fraction
                    if indent_diff > 0.05:
                        is_indented = True
                if elem.top_gap_ratio > 1.2 or is_indented:  # ty: ignore[unsupported-operator] unimplemented code, top_gap_ratio can be None
                    self.boxes.append(Box())
                self.boxes[-1].append(elem)


class Page:
    def __init__(self, page: _Element, font_map: FontMap, opts: Values, log: Log, idc: Iterator[int]) -> None:
        def text_cmp(first: Text, second: Text) -> int:
            # Compare 2 text objects.
            # Order by line (top/bottom) then left
            if (first.top <= second.top and first.bottom >= second.bottom - BOTTOM_FACTOR) or (
                second.top <= first.top and second.bottom >= first.bottom - BOTTOM_FACTOR
            ):
                # Overlap = same line
                if first.left < second.left:
                    return -1
                elif first.left == second.left:
                    return 0
                return 1
            # Different line so sort into line number
            if first.bottom < second.bottom:
                return -1
            elif first.bottom == second.bottom:
                return 0
            return 1

        # The sort comparison caller
        from functools import cmp_to_key

        self.opts, self.log = opts, log
        self.font_map = font_map
        self.number = int(cast('str', page.get('number')))  # pdftohtml always outputs number
        self.odd_even = self.number % 2  # Odd = 1
        self.top, self.left, self.width, self.height = float_attrs(page, 'top', 'left', 'width', 'height')
        self.id = f'page{self.number}'
        self.page_break_after = False
        # Does the previous page end part way through a sentence?
        self.starts_mid_sentence = False

        self.texts: list[Text] = []
        self.imgs: list[Image] = []
        self.elements: list[Text | Image] = []
        self.document_font_stats: FontSizeStats | None = None
        # Set margins to values that will get adjusted
        self.left_margin = self.width
        self.right_margin: float = 0
        # For whether page number has been put in <a>
        self.id_used = 0

        for text in page.xpath('descendant::text'):
            self.texts.append(Text(text, self.font_map, self.opts, self.log, idc))
            text = self.texts[-1]
            # Check within page boundaries.
            # Remove lines of only spaces.  Could be <i> </i> etc., but process later
            # Need to keep any href= (and others?)
            if text.is_spaces or text.top < self.top or text.top > self.height or text.left > self.left + self.width or text.left < self.left:
                # and re.match(r'href=', text.raw) is None:
                self.texts.remove(text)
            elif (self.opts.pdf_header_skip <= 0 or text.top >= self.opts.pdf_header_skip) and (
                self.opts.pdf_footer_skip <= 0 or text.top <= self.opts.pdf_footer_skip
            ):
                # Remove leading spaces and make into indent
                # Assume 1 space < 1 av_char_width?
                s = 0
                # Test above has shown string is not all spaces
                # but it could hold no text
                while s < len(text.text_as_string) and text.text_as_string[s] == ' ':
                    s += 1
                if s > 2:  # Allow two leading spaces
                    # Assume this is a standard indent
                    # Normally text.indented gets set later
                    text.indented = 1
                    w = round(s * text.average_character_width / 2.0)  # Spaces < avg width
                    matchObj = re.match(r'^\s*(<[^>]+>)?\s*(.*)$', text.raw)
                    assert matchObj is not None
                    t1 = matchObj.group(1)
                    t2 = matchObj.group(2)
                    if t1 is None:
                        t1 = ''
                    if t2 is None:
                        t2 = ''
                    text.raw = t1 + t2
                    text.text_as_string = text.text_as_string[s:]
                    text.left += w  # Add indent
                    text.last_left += w
                    text.width -= w  # Reduce width
                    text.final_width -= w
                self.left_margin = min(text.left, self.left_margin)
                self.right_margin = max(text.right, self.right_margin)
                # Change #nnn to #page_nnn in hrefs
                matchObj = re.match(r'^(.*)(<a href)(.+)("index.html#)(\d+)(".+)$', text.raw)
                if matchObj is not None:
                    text.raw = matchObj.group(1) + matchObj.group(2) + matchObj.group(3) + matchObj.group(4) + 'page_' + matchObj.group(5) + matchObj.group(6)

            else:
                # Not within text boundaries
                self.texts.remove(text)

        # Find any image occurrences if requested
        # These can be interspersed with text
        if not self.opts.no_images:
            for img in page.xpath('descendant::image'):
                self.imgs.append(Image(img, self.width, self.height, self.opts, self.log, idc))

        self.textwidth = self.right_margin - self.left_margin

        # Sort into page order.  bottom then left
        # NB. This is only approximate as different sized characters
        #     can mean sections of a line vary in top or bottom.
        #     bottom is less varied than top, but is not guaranteed.
        # Multi-line characters make things even more interesting.
        self.texts.sort(key=cmp_to_key(text_cmp))

        self.font_size_stats: dict[float, float] = {}
        self.average_text_height: float = 0
        for t in self.texts:
            if t.font_size not in self.font_size_stats:
                self.font_size_stats[t.font_size] = 0
            self.font_size_stats[t.font_size] += len(t.text_as_string)
            self.average_text_height += t.height
        if len(self.texts):
            self.average_text_height /= len(self.texts)

        self.font_size_stats = FontSizeStats(self.font_size_stats)

        # Sort the page into columns. The sort is stable, so within a column
        # the texts stay in the page order worked out above.
        self.column_count = self.find_columns()
        if self.column_count > 1:
            self.texts.sort(key=attrgetter('column'))
        # How far each column is to the right of the leftmost one, set once
        # headers and footers have been removed
        self.column_offsets: dict[int, float] = {}

    def rows(self) -> list[list[Text]]:
        # The texts of the page grouped into rows, two texts being in the same
        # row if they overlap vertically by more than half the height of the
        # shorter of the two
        ans: list[list[Text]] = []
        current: list[Text] = []
        top = bottom = 0.0
        for t in sorted(self.texts, key=attrgetter('top')):
            if current:
                overlap = min(bottom, t.bottom) - max(top, t.top)
                if overlap > 0.5 * min(bottom - top, t.height):
                    current.append(t)
                    top, bottom = min(top, t.top), max(bottom, t.bottom)
                    continue
                ans.append(current)
            current = [t]
            top, bottom = t.top, t.bottom
        if current:
            ans.append(current)
        return ans

    def find_gutters(self) -> list[tuple[int, int]]:
        # The x ranges of the page that the text does not cross, which is what
        # separates one column of text from the next. Looking at the page as a
        # whole rather than at the gap between two fragments is what tells a
        # gutter apart from the wide spacing of a justified line, as the latter
        # does not line up from one row to the next.
        rows = self.rows()
        if len(rows) < COLUMN_MIN_ROWS:
            return []
        left = int(min(t.left for t in self.texts))
        right = int(max(t.right for t in self.texts)) + 1
        width = right - left
        if width < 1:
            return []
        # How many rows have text crossing each x position of the page. Each
        # row contributes the union of the x ranges of its fragments, counted
        # into a difference array so that this costs no more than the number
        # of fragments on the page plus its width.
        diff = [0] * (width + 1)
        for row in rows:
            start = end = -1
            for t in sorted(row, key=attrgetter('left')):
                a = min(width, max(0, int(t.left) - left))
                b = min(width, max(0, int(t.right) - left))
                if b <= a:
                    continue
                if start < 0:
                    start, end = a, b
                elif a <= end:  # overlaps or touches the range being built
                    end = max(end, b)
                else:
                    diff[start] += 1
                    diff[end] -= 1
                    start, end = a, b
            if start >= 0:
                diff[start] += 1
                diff[end] -= 1
        # Every maximal run of x positions that few enough rows cross. At
        # least one row is always allowed to cross, otherwise a single full
        # width heading would hide the gutter of a short page.
        max_crossings = max(1, int(COLUMN_CROSS_FACTOR * len(rows)))
        min_width = max(1, int(COLUMN_MIN_GUTTER * self.average_text_height))
        # Narrower gutters, as typeset by LaTeX for instance, need the text on
        # one side of them to line up as well, and to be wider than a space
        chars = sum(len(t.text_as_string) for t in self.texts)
        char_width = sum(t.width for t in self.texts) / max(1, chars)
        min_narrow_width = max(1, int(COLUMN_MIN_NARROW_GUTTER * self.average_text_height), int(COLUMN_NARROW_GUTTER_CHARS * char_width) + 1)
        ans: list[tuple[int, int]] = []
        start: int | None = None
        crossing = 0
        for i in range(width):
            crossing += diff[i]
            if crossing <= max_crossings:
                if start is None:
                    start = i
            elif start is not None:
                # A run reaching either edge of the text is a margin rather
                # than a gutter, and a run that reaches the right hand edge
                # never gets here as it is not followed by any text
                if start > 0 and (i - start >= min_width or (i - start >= min_narrow_width and self.lines_up_at_gutter(rows, left + start, left + i))):
                    ans.append((left + start, left + i))
                start = None
        return ans

    def lines_up_at_gutter(self, rows: list[list[Text]], gutter_left: float, gutter_right: float) -> bool:
        # Whether the text on one side of a strip of the page lines up along
        # it, as the text of a column does: its lines start at the left of the
        # column, and, if justified or right to left, end at its right. The
        # gaps between words of a page of prose, even ones that happen to line
        # up from one row to the next, are not followed by text that does.
        starts = ends = count = 0
        for row in rows:
            before = [t.right for t in row if t.right <= gutter_left + SAME_INDENT]
            after = [t.left for t in row if t.left >= gutter_right - SAME_INDENT]
            if not before or not after:
                continue
            count += 1
            if abs(min(after) - gutter_right) <= SAME_INDENT:
                starts += 1
            if abs(max(before) - gutter_left) <= SAME_INDENT:
                ends += 1
        if count < COLUMN_MIN_ROWS:
            return False
        return max(starts, ends) >= COLUMN_NARROW_GUTTER_ALIGNED * count

    def find_columns(self) -> int:
        # Split the page into columns at its gutters and record where in the
        # reading order each text is, as a (band, column) pair. A band is a
        # horizontal slice of the page, started by an element that spans the
        # gutters, such as a heading over a two column body. Within a band the
        # columns are read one after the other. Returns the number of columns
        # found, one meaning the page is not split and nothing is changed.
        gutters = self.find_gutters()
        if not gutters:
            return 1
        boundaries = [(a + b) / 2.0 for a, b in gutters]

        def column_of_extent(left: float, right: float) -> int:
            # -1 for an element that spans a gutter rather than sitting in a
            # column, so that it is read before the columns it spans
            for b in boundaries:
                if left < b < right:
                    return -1
            centre = (left + right) / 2.0
            for i, b in enumerate(boundaries):
                if centre < b:
                    return i
            return len(boundaries)

        # The fragments of a row that are no further apart than the space
        # between words, and much closer together than the width of a gutter,
        # are parts of the same text, such as the words of a heading in small
        # capitals, which pdftohtml splits at each change of size. They are in
        # a column, or span the gutters, together, so that they can be joined
        # into a line. The lines of two columns that both reach into a narrow
        # gutter are further apart than a space.
        rows = self.rows()
        chars = sum(len(t.text_as_string) for t in self.texts)
        char_width = sum(t.width for t in self.texts) / max(1, chars)
        max_gap = min(min(b - a for a, b in gutters) / 2.0, char_width)
        column_of_text: dict[int, int] = {}
        for row in rows:
            group: list[Text] = []
            group_right = 0.0
            for t in sorted(row, key=attrgetter('left')) + [None]:
                if t is not None and group and t.left - group_right < max_gap:
                    group.append(t)
                    group_right = max(group_right, t.right)
                    continue
                if group:
                    idx = column_of_extent(min(g.left for g in group), group_right)
                    for g in group:
                        column_of_text[id(g)] = idx
                if t is not None:
                    group, group_right = [t], t.right

        def column_of(t: Text) -> int:
            return column_of_text[id(t)]

        columns: list[list[Text]] = [[] for _ in range(len(boundaries) + 1)]
        for t in self.texts:
            idx = column_of(t)
            if idx >= 0:
                columns[idx].append(t)
        # A gutter with too little text on one side of it is a margin or an
        # aside rather than a column boundary
        sizes = [sum(len(t.text_as_string) for t in c) for c in columns]
        total = sum(sizes)
        if not total or min(sizes) < COLUMN_MIN_SHARE * total:
            return 1
        # Count the rows of each column separately, a column of prose has to
        # have both enough of them and enough text on each of them
        row_counts = [0] * len(columns)
        for row in rows:
            for i in {column_of(t) for t in row} - {-1}:
                row_counts[i] += 1
        for size, row_count in zip(sizes, row_counts):
            if row_count < COLUMN_MIN_ROWS or size < COLUMN_MIN_CHARS_PER_ROW * row_count:
                return 1
        from calibre.ebooks.pdf.bidi import is_predominantly_rtl

        # On a right-to-left page the rightmost column is read first
        rtl = is_predominantly_rtl(''.join(t.text_as_string for t in self.texts))
        last = len(boundaries)
        band = 0
        for row in rows:
            # A row with a spanning element ends the band above it and leads
            # the next. All of the row is in the next band, as the parts of a
            # line in a column can have different tops, such as words in
            # small capitals, and must not be split between bands.
            if any(column_of(t) < 0 for t in row):
                band += 1
            for t in row:
                idx = column_of(t)
                t.column = (band, -1) if idx < 0 else (band, last - idx if rtl else idx)
        return len(columns)

    @property
    def is_empty(self) -> bool:
        # There is nothing in this Page
        return len(self.texts) == 0 and len(self.imgs) == 0

    def unwrap_width(self, t: Text) -> float:
        # The width that a line has to be wider than to be joined to the next
        # line. On a page split into columns it is a share of the width of a
        # column rather than the page, otherwise no line in a column is long
        # enough to be joined, and every line becomes a paragraph.
        width = self.width
        if self.column_count > 1 and t.column[1] >= 0:
            width /= self.column_count
        return width * self.opts.unwrap_factor

    def merge_columns(self, stats: DocStats) -> None:
        """
        Join a paragraph that ends at the bottom of a column to the one at the
        top of the next column, if that is its continuation: it starts at the
        left of its column, rather than at the indent of paragraphs, and the
        last line of the first fills its column, or stops part way through a
        sentence, as the paragraphs continued on the next page are found by
        PDFDocument.merge_pages(). Headings, centered text and the like are
        never joined.
        """
        if self.column_count < 2 or len(self.texts) < 2:
            return
        # The extent of each column, and the top and bottom of the columns of
        # each band
        rights: dict[tuple[int, int], float] = {}
        tops: dict[int, float] = {}
        bottoms: dict[int, float] = {}
        for t in self.texts:
            band, idx = t.column
            if idx >= 0:
                rights[t.column] = max(rights.get(t.column, 0), t.right)
                tops[band] = min(tops.get(band, t.top), t.top)
                bottoms[band] = max(bottoms.get(band, t.bottom), t.bottom)
        line_space = max(stats.line_space, self.average_text_height)
        left_min = self.stats_left_min
        i = 1
        # The column of the last line of the previous text, which changes
        # when it is joined to the next column
        last_column = self.texts[0].column
        while i < len(self.texts):
            first, second = self.texts[i - 1], self.texts[i]
            band, idx = second.column
            if (
                idx >= 0
                and last_column[0] == band
                and 0 <= last_column[1] < idx
                and first.tag == 'p'
                and second.tag == 'p'
                and first.align == 'L'
                and second.align == 'L'
                and second.indented == 0
                and second.margin_left == 0
                and second.blank_line_before == 0
                and abs(second.left - left_min - self.column_offset(second)) <= max(SAME_INDENT, second.average_character_width)
                and first.bottom >= bottoms[band] - line_space
                and second.top <= tops[band] + line_space
                and abs(first.font_size - second.font_size) < 0.5
                and 'href=' not in second.raw
                and '"float:right"' not in first.raw
                and not adjacent_quotes(first.text_as_string, second.text_as_string)
                and self.continues_in(first, second, rights[last_column])
            ):
                first.coalesce(second, self.number, self.left_margin, self.right_margin, next_column=True)
                last_column = second.column
                del self.texts[i]
                continue
            last_column = second.column
            i += 1

    def continues_in(self, first: Text, second: Text, column_right: float) -> bool:
        # Whether the paragraph first is continued by second, as its last line
        # is full, not leaving room for the first word of second, or it stops
        # part way through a sentence
        if re.match(r'.*[a-z,-]\s*$', first.text_as_string) is not None or re.match(r'^\s*[a-z,-]', second.text_as_string) is not None:
            return True
        word = re.match(r'^\s*(\S+)', second.text_as_string)
        if word is None:
            return False
        return column_right - first.last_right <= len(word.group(1)) * second.average_character_width

    def find_column_offsets(self) -> None:
        # On a page split into columns, how far the left margin of each column
        # is to the right of that of the leftmost one. Subtracting it from the
        # left of a line puts all the columns at the same left, so that the
        # left margin and paragraph indent of the document are found, and
        # used, the same way as for a page with a single column. The left
        # margin of a column is its most common left, as that is where most of
        # the lines of a paragraph start.
        self.column_offsets = {}
        if self.column_count < 2:
            return
        lefts: dict[int, dict[float, int]] = {}
        for t in self.texts:
            idx = t.column[1]
            if idx >= 0:
                counts = lefts.setdefault(idx, {})
                left = round(t.left)
                counts[left] = counts.get(left, 0) + 1
        if not lefts:
            return
        margins = {idx: max(counts, key=lambda l, c=counts: (c[l], -l)) for idx, counts in lefts.items()}
        base = min(margins.values())
        self.column_offsets = {idx: margin - base for idx, margin in margins.items()}

    def column_offset(self, t: Text) -> float:
        return self.column_offsets.get(t.column[1], 0) if t.column[1] >= 0 else 0

    def find_match(self, frag: Text) -> Text | None:
        # We have not yet worked out the stats, specifically line_spacing
        # Approximate the line spacing for checking overlapped lines
        line_height = frag.bottom - frag.top
        for t in self.texts:
            if t is not frag and t.column == frag.column:
                # Do the parts of a line overlap?
                # Some files can have separate lines overlapping slightly
                # BOTTOM_FACTOR allows for this
                top = min(frag.top, t.top)
                bot = max(frag.bottom, t.bottom)
                if bot - top < line_height * HEIGHT_FACTOR and (
                    (frag.top == t.top or frag.bottom == t.bottom)
                    or (frag.top < t.top and frag.bottom > t.top + BOTTOM_FACTOR)
                    or (frag.top < t.top and frag.bottom + BOTTOM_FACTOR > t.bottom)
                    or (t.top < frag.top and t.bottom > frag.top + BOTTOM_FACTOR)
                    or (t.top < frag.top and t.bottom + BOTTOM_FACTOR > frag.bottom)
                ):
                    return t  # Force match if same line
                    # Sorting can put parts of a line in the wrong order if there are small chars
                    if t.left < frag.left:
                        hdelta = frag.left - t.right
                    else:
                        hdelta = t.left - frag.right
                    hoverlap = COALESCE_FACTOR * frag.average_character_width
                    if hdelta > -hoverlap and hdelta < hoverlap:
                        return t
        return None

    def join_fragments(self, opts: Values) -> None:
        # Join fragments on a line
        # Do some basic checks on structure

        match_found = True
        tind = 0
        while match_found:
            match_found, match = False, None
            while tind < len(self.texts):
                frag = self.texts[tind]
                match = self.find_match(frag)
                if match is not None:
                    match_found = True
                    # Because texts are sorted top, left we can get small chars on the same line
                    # appearing after larger ones, even though they are further left
                    if frag.left > match.left:
                        x = frag
                        frag = match
                        match = x
                    if match.left < frag.right:
                        # Text overlaps. Do we have a blurred character?
                        if (
                            len(match.text_as_string) == 1
                            and len(frag.text_as_string) != 0
                            and match.left + match.width > frag.right
                            and frag.text_as_string[-1] == match.text_as_string[0]
                        ):
                            break  # Overlapping same character, so ignore it
                    frag.coalesce(
                        match, self.number, self.left_margin, self.right_margin, same_line=True, in_column=self.column_count > 1 and frag.column[1] >= 0
                    )
                    break  # Leave tind
                tind += 1
            if match is not None:
                self.texts.remove(match)

    def check_centered(self, stats: DocStats) -> None:
        # Check for centered text
        # Also check for right aligned, and basic chapter structure

        # If there are different left/indents, need to adjust for this page

        # The centering check would fail where all lines on a page are centered
        # so use stats_left, stats_right, and stats_indent
        first = True
        # Assume not Contents
        self.contents = False
        left_max = self.stats_left_max
        indent_min = self.stats_indent_min
        indent_max = self.stats_indent_max

        m = len(self.texts)
        column_widths: dict[tuple[int, int], float] = {}
        # On a page split into columns, the margins of text in a column are
        # those of the column, as if it were the text of the whole page: its
        # left is shifted to that of the leftmost column, and the space to the
        # right of the column is that to the right of the text of the page
        column_rights: dict[int, float] = {}
        for t in self.texts:
            column_widths[t.column] = max(column_widths.get(t.column, 0), t.right - t.left)
            if self.column_offsets and t.column[1] >= 0:
                column_rights[t.column[1]] = max(column_rights.get(t.column[1], 0), t.right)

        def right_margin(t: Text, right: float) -> float:
            if t.column[1] in column_rights and t.column[1] >= 0:
                return self.width - self.stats_right + column_rights[t.column[1]] - right
            return self.width - right

        for i in range(m):
            t = self.texts[i]
            shift = self.column_offset(t) if column_rights else 0
            lmargin = t.last_left - shift  # Allow for lines joined into a para
            multiline = t.line_count > 1
            if multiline:
                rmargin = right_margin(t, t.last_right)  # Right of a coalesced paragraph
            else:
                rmargin = right_margin(t, t.right)  # Right of a coalesced line
            # Do we have a sequence of indented lines?
            xmargin = ymargin = -1
            if i > 0:
                xmargin = self.texts[i - 1].last_left - (self.column_offset(self.texts[i - 1]) if column_rights else 0)
            if i < m - 1:
                ymargin = self.texts[i + 1].last_left - (self.column_offset(self.texts[i + 1]) if column_rights else 0)

            # Don't want to set headings on a Contents page
            # NB Doesn't work where Contents goes to another page
            if re.match(r'(?i)^\s*(table of )?contents\s*$', t.text_as_string) is not None:
                self.contents = True
                t.tag = 'h2'  # It won't get set later
            # Centered if left and right margins are within FACTOR%
            # Because indents can waver a bit, use between indent_min and indent_max as == indent
            if (
                (lmargin < indent_min or lmargin > indent_max)
                and lmargin > left_max
                # Long lines starting where many others do, such as code, are
                # aligned there, not centered
                and not (t.right - t.left > self.textwidth / 3 and any(abs(lmargin - k) <= SAME_INDENT for k in self.stats_common_lefts))
                and lmargin not in {xmargin, ymargin}
                and lmargin >= rmargin - rmargin * CENTER_FACTOR
                and lmargin <= rmargin + rmargin * CENTER_FACTOR
                # All the lines of a centered paragraph are centered, not just
                # its last one, which can end anywhere
                and (not multiline or abs(t.left - shift - right_margin(t, t.right)) <= right_margin(t, t.right) * CENTER_FACTOR)
                and '"float:right"' not in t.raw
            ):
                # and t.left + t.width + t.left >= self.width + l_offset - t.average_character_width \
                # and t.left + t.width + t.left <= self.width + l_offset + t.average_character_width:
                t.align = 'C'
            # Right aligned if left > FACTOR% of right
            elif lmargin > indent_max and lmargin > rmargin * RIGHT_FACTOR:
                # and t.right >= self.width - t.average_character_width:
                # What about right-aligned but indented on right?
                # What about indented rather than right-aligned?
                t.align = 'R'
            if not self.contents:
                # We can get <a href=...Chapter...  Should this check be done?
                # if 'href=' not in t.raw:
                # Check for Roman numerals as the only thing on a line
                if re.match(r'^\s*[iIxXvV]+\s*$', t.text_as_string) is not None:
                    t.tag = 'h3'
                # Check for centered digits only
                elif first and t.align == 'C' and re.match(r'^\s*\d+\s*$', t.text_as_string) is not None:
                    t.tag = 'h2'
                elif re.match(r'(?i)^\s*part\s[A-Za-z0-9]+$', t.text_as_string) is not None:
                    t.tag = 'h1'
                # Check for 'Chapter' or a centered word at the top of the page
                # Some PDFs have chapter starts within the page so this check often fails
                elif (
                    self.is_chapter_heading(t, self.texts[i + 1] if i + 1 < m else None, first, column_widths[t.column], stats)
                    or (first and t.align == 'C' and is_cased_title(t.text_as_string))
                    # Not smaller text, such as labels in a figure
                    or (first and (t.start_font_size_em == 0 or t.start_font_size_em >= 0.95) and is_capitals(t.text_as_string))
                ):
                    t.tag = 'h2'
            first = False

        # Now check image alignment
        for i in self.imgs:
            lmargin = i.left
            rmargin = self.width - i.right
            if lmargin > left_max and lmargin != indent_min and lmargin >= rmargin - rmargin * CENTER_FACTOR and lmargin <= rmargin + rmargin * CENTER_FACTOR:
                i.align = 'C'

    @property
    def ends_mid_sentence(self) -> bool:
        # Does the page end with text that stops part way through a sentence?
        # Ignore trailing digits, as they are likely to be page numbers.
        if not self.texts or (self.imgs and self.imgs[-1].bottom > self.texts[-1].bottom):
            return False
        return re.search(r'([^\W\d_]|[,;-])\s*$', self.texts[-1].text_as_string) is not None

    def is_chapter_heading(self, t: Text, following: Text | None, first: bool, column_width: float, stats: DocStats) -> bool:
        # Is this text a chapter, prologue or epilogue title? Body prose can
        # also start with these words, so unless the text is just the bare word
        # "prologue" or "epilogue", require a cue that it is set apart as a
        # title rather than being part of a paragraph. following is the next
        # text on the page and first is True for the first text on the page.
        text = t.text_as_string
        if re.match(r'(?i)^\s*(prologue|epilogue)\s*$', text) is not None:
            return True
        if re.match(r'(?i)^\s*(chapter\s|prologue\b|epilogue\b)', text) is None:
            return False
        if t.line_count > 3:  # Too long for a title, whatever its formatting
            return False
        if t.align == 'C' or t.start_font_size_em >= HEADING_FONT_FACTOR:
            return True
        # The remaining cues are weaker, so not if the text could be the end of
        # a sentence continued from the previous page or one in mid sentence
        if (first and self.starts_mid_sentence) or not text.lstrip()[:1].isupper():
            return False
        # A single short line, as wrapped prose fills the width of its column
        if t.line_count == 1 and t.right - t.left <= column_width * SHORT_TITLE_FACTOR:
            return True
        # Set apart by gaps before and after it. The top of the page counts as
        # a gap, as blank_line_before is never set for the first text on a page.
        gap_after = following is not None and stats.para_space > 0 and following.bottom - t.bottom > stats.para_space * SECTION_FACTOR
        return (first or t.blank_line_before > 0) and gap_after

    def coalesce_paras(self, stats: DocStats) -> None:
        # Join lines into paragraphs
        left_min = self.stats_left_min
        left_max = self.stats_left_max
        indent_min = self.stats_indent_min
        indent_max = self.stats_indent_max
        # On a page split into columns, the left and right of the text of each
        # column, for the lines in it
        column_extents: dict[int, tuple[float, float]] = {}
        if self.column_offsets:
            for t in self.texts:
                idx = t.column[1]
                if idx >= 0:
                    l, r = column_extents.get(idx, (t.left, t.right))
                    column_extents[idx] = min(l, t.left), max(r, t.right)

        def wrapped_large_text(self: Page, first_text: Text, second_text: Text, stats: DocStats) -> bool:
            # Text in a larger font than the body, such as a heading, wrapped
            # onto the next line, as its first word did not fit on this line.
            # Its lines are further apart than those of the body, in
            # proportion to its size, and it is often short and centered.
            body_size = self.document_font_stats.most_common_size if self.document_font_stats is not None else 0
            if body_size <= 0 or first_text.font_size < body_size * HEADING_FONT_FACTOR or second_text.font_size != first_text.font_size:
                return False
            size = first_text.font_size / body_size
            if (
                first_text.column != second_text.column
                # Headings are short, and a single phrase, unlike rows of a
                # table in a large font, with wide gaps between their cells
                or first_text.line_count >= WRAPPED_LARGE_TEXT_MAX_LINES
                or '   ' in first_text.text_as_string
                or '   ' in second_text.text_as_string
                or 'href=' in second_text.raw
                or '"float:right"' in first_text.raw
                or CONTENTS_ENTRY.search(first_text.text_as_string) is not None
                or (first_text.monospace and second_text.monospace)
            ):
                return False
            if second_text.top <= first_text.top or first_text.bottom + stats.line_space * size * (1 + LINE_FACTOR) < second_text.bottom:
                return False
            tolerance = max(SAME_INDENT, second_text.average_character_width)
            same_left = abs(second_text.left - first_text.last_left) <= tolerance
            same_centre = abs((second_text.left + second_text.right) - (first_text.last_left + first_text.last_right)) <= 2 * tolerance
            if not same_left and not same_centre:
                return False
            first_word = re.match(r'\s*(\S+)', second_text.text_as_string)
            if first_word is None:
                return False
            # The width of the text of the document, not just this page, which
            # can have only a few lines, such as a title page
            width = max(self.textwidth, self.stats_right - self.stats_left_min)
            if first_text.column[1] in column_extents:
                l, r = column_extents[first_text.column[1]]
                width = r - l
            spare = width - (first_text.last_right - first_text.last_left)
            return (len(first_word.group(1)) + 1) * second_text.average_character_width > spare

        def can_merge(self: Page, first_text: Text, second_text: Text, stats: DocStats) -> bool:
            # Can two lines be merged into one paragraph?
            # Some PDFs have a wandering left margin which is consistent on a page
            # but not within the whole document.  Hence use self.stats_left
            # Try to avoid close double quote at end of one and open double quote at start of next.
            #
            # The left can wander by a few (SAME_INDENT) pixels.
            # "float:left" occurs where there is a multi-line character, so indentation is messed up
            same_left = bool(first_text.last_left - SAME_INDENT <= second_text.left <= first_text.last_left + SAME_INDENT)
            # Lines of a block of justified text reach the right of the text of
            # the document, unlike the last line of a paragraph
            right = column_extents[first_text.column[1]][1] if first_text.column[1] in column_extents else self.stats_right
            full = first_text.last_right >= right - first_text.average_character_width
            # The margins of the column the lines are in
            shift = self.column_offset(second_text)
            # The continuation of a list item, unless its text starts at the
            # indent of paragraphs, and it ends a sentence, when the next line
            # can be the first line of a paragraph
            continues_item = (
                first_text.hanging_left is not None
                and abs(second_text.left - first_text.hanging_left) <= SAME_INDENT
                and not (
                    indent_min + shift - SAME_INDENT <= first_text.hanging_left <= indent_max + shift + SAME_INDENT
                    and SENTENCE_END.search(first_text.text_as_string) is not None
                )
            )
            if wrapped_large_text(self, first_text, second_text, stats):
                return True
            if (
                (
                    (
                        second_text.left < left_min + shift + second_text.average_character_width
                        and (same_left or (second_text.left < first_text.last_left and (first_text.indented > 0 or '"float:left"' in first_text.raw)))
                    )
                    or (same_left and first_text.indented == 0 and second_text.left >= indent_min + shift)
                    or continues_item
                    or (same_left and first_text.indented == second_text.indented and second_text.indented > 1)
                    # A block of text at the indent of paragraphs, rather than
                    # one line paragraphs
                    or (same_left and first_text.indented == 1 and full and SENTENCE_END.search(first_text.text_as_string) is None)
                    or (second_text.left >= first_text.last_left and second_text.bottom <= first_text.bottom)
                )
                and first_text.column == second_text.column
                # Lines of code are not paragraphs, unless all the text is in
                # the same monospaced font
                and not (first_text.monospace and second_text.monospace and not stats.monospace_body)
                and 'href=' not in second_text.raw
                and '"float:right"' not in first_text.raw
                and CONTENTS_ENTRY.search(first_text.text_as_string) is None
                and first_text.bottom + stats.line_space + (stats.line_space * LINE_FACTOR) >= second_text.bottom
                and first_text.final_width > self.unwrap_width(first_text)
                and not adjacent_quotes(first_text.text_as_string, second_text.text_as_string)
            ):
                # This has checked for single quotes (9...6), double quotes (99...66), and "..."
                # at end of 1 line then start of next as a check for Don't merge
                return True
            return False

        # Loop through texts elements and coalesce if same lmargin
        # and no large gap between lines
        # Have to restart loop if an entry is removed
        # Doesn't work well with things like Contents list, hence check href
        match_found = True
        last_frag = None
        tind = 0
        while match_found:
            match_found, match = False, None
            # Same left margin probably means coalesce
            while tind < len(self.texts):
                frag = self.texts[tind]
                # Remove lines of only spaces
                if frag.is_spaces:
                    match = frag
                    break  # Leave tind

                if last_frag is not None and frag != last_frag and can_merge(self, last_frag, frag, stats):
                    last_frag.coalesce(frag, self.number, self.left_margin, self.right_margin)
                    # Check for centred done later
                    match = frag
                    break  # Leave tind
                # Check for start of a paragraph being indented
                # Ought to have some way of setting a standard indent
                elif frag.tag == 'p':
                    shift = self.column_offset(frag)
                    if frag.indented == 0 and frag.align != 'C' and frag.left > left_max + shift + frag.average_character_width:
                        # Is it approx self.stats_indent?
                        if indent_min + shift <= frag.left <= indent_max + shift:
                            frag.indented = 1  # 1em
                        else:  # Assume left margin of approx = number of chars
                            # Should check for values approx the same, as with indents
                            frag.margin_left = round(((frag.left - left_min - shift) / self.stats_margin_px) + 0.5)
                    if last_frag is not None and stats.para_space > 0 and frag.bottom - last_frag.bottom > stats.para_space * SECTION_FACTOR:
                        # and frag.top - last_frag.bottom > frag.height + stats.line_space + (stats.line_space*LINE_FACTOR):
                        frag.blank_line_before = 1
                last_frag = frag
                tind += 1
            if match is not None:
                match_found = True
                self.texts.remove(match)  # Leave tind

    def remove_head_foot_regex(self, opts: Values) -> None:

        # Remove headers or footers from a page
        # if there is a regex supplied
        if len(opts.pdf_header_regex) > 0 and len(self.texts) > 0:
            # Remove lines if they match
            for i in range(LINE_SCAN_COUNT):
                if len(self.texts) < 1:
                    break
                if re.match(opts.pdf_header_regex, self.texts[0].text_as_string) is not None:
                    # There could be fragments which are spread out, so join_fragments has not coalesced them
                    # Not sure that this would work as it relies on the first fragment matching regex
                    t = self.texts[0]
                    # match = self.find_match(t)
                    # while match is not None:
                    #     self.texts.remove(match)
                    #     match = self.find_match(t)
                    self.texts.remove(t)

        if len(opts.pdf_footer_regex) > 0 and len(self.texts) > 0:
            # Remove the last lines if they match
            for i in range(LINE_SCAN_COUNT):
                if len(self.texts) < 1:
                    break
                if re.match(opts.pdf_footer_regex, self.texts[-1].text_as_string) is not None:
                    # There could be fragments which are spread out, so join_fragments has not coalesced them
                    t = self.texts[-1]
                    # match = self.find_match(t)
                    # while match is not None:
                    #     self.texts.remove(match)
                    #     match = self.find_match(t)
                    self.texts.remove(t)

    def create_page_format(self, stats: DocStats, opts: Values) -> None:
        # Join fragments into lines
        # then remove any headers/footers/unwanted areas

        self.update_font_sizes(stats)

        # Join fragments on a line
        self.join_fragments(opts)

        # Every Text is now a complete line, so right-to-left lines can be
        # converted from the visual order pdftohtml emits into logical order
        for text in self.texts:
            text.convert_visual_order_to_logical()

        # This processes user-supplied regex for header/footer
        # Do this before automatic actions
        self.remove_head_foot_regex(opts)

    def find_margins(
        self,
        tops: dict[float, int],
        indents: dict[float, int],
        first_line_indents: dict[tuple[float, float], int],
        line_spaces: dict[float, int],
        body_line_spaces: dict[float, int],
        bottoms: dict[float, int],
        rights: dict[float, int],
    ) -> None:

        # from collections import Counter

        # Should check for left margin and indent for this page
        # Find the most used top, left margins, and gaps between lines
        # The most used font will be treated as size 1em
        max_bot: float = 0
        max_right: float = 0
        max_space: float = 0
        last_top: float = 0
        last_font_size: float = 0
        # Gaps between consecutive lines that are both in the body font size are
        # also recorded separately, so that gaps between lines in a smaller or
        # larger font, such as code, captions or headings, cannot be mistaken
        # for the line or paragraph spacing of the body text.
        body_size = self.document_font_stats.most_common_size if self.document_font_stats is not None else -1
        # The first line of a paragraph that continues on the next line is full
        text_left = min((t.left for t in self.texts), default=0)
        text_right = max((t.right for t in self.texts), default=0)
        full_right = text_left + FIRST_LINE_MIN_WIDTH_FRACTION * (text_right - text_left)
        # On a page split into columns, lefts are recorded as if all the
        # columns were at the left of the leftmost one, and a line is full if
        # it fills its column
        self.find_column_offsets()
        column_full_right: dict[int, float] = {}
        if self.column_offsets:
            extents: dict[int, tuple[float, float]] = {}
            for t in self.texts:
                idx = t.column[1]
                l, r = extents.get(idx, (t.left, t.right))
                extents[idx] = min(l, t.left), max(r, t.right)
            column_full_right = {idx: l + FIRST_LINE_MIN_WIDTH_FRACTION * (r - l) for idx, (l, r) in extents.items()}
        # last_bottom = 0
        first = True
        for i, text in enumerate(self.texts):
            top = text.top
            left = text.left
            if round(left) != left:
                text.left = left = round(left)
            right = text.right
            if round(right) != right:
                text.right = right = round(right)
            if first:
                tops[top] = tops.get(top, 0) + 1
                first = False
            else:
                # Space from 1 line to the next
                space = abs(top - last_top)
                # Beware of multiple text on same line. These look like small
                # spacing. The height is that of the font bounding box, which
                # can be much more than the line spacing, so only half of it.
                if text.height <= 2 * space:
                    line_spaces[space] = line_spaces.get(space, 0) + 1
                    if text.font_size == body_size and last_font_size == body_size:
                        body_line_spaces[space] = body_line_spaces.get(space, 0) + 1
                elif not max_space:
                    max_space = space  # Remember first in case of short docs

            last_top = top
            last_font_size = text.font_size
            max_bot = max(max_bot, text.bottom)

            max_right = max(max_right, text.right)

            offset = self.column_offset(text)
            left -= offset
            indents[left] = indents.get(left, 0) + 1
            # Full lines followed by a line further left, as the first line of
            # an indented paragraph is, with the left of the line after them
            if i + 1 < len(self.texts) and right >= column_full_right.get(text.column[1], full_right):
                following = self.texts[i + 1]
                following_left = round(following.left) - offset
                if following_left < left - SAME_INDENT and 0 < following.top - top <= 2 * max(text.height, 1) and following.column == text.column:
                    first_line_indents[(left, following_left)] = first_line_indents.get((left, following_left), 0) + 1

        if max_bot > 0:
            bottoms[max_bot] = bottoms.get(max_bot, 0) + 1
        if max_right > 0:
            rights[max_right] = rights.get(max_right, 0) + 1
        if max_space > 0 and not line_spaces:
            # Nothing has been set up, so create one to avoid empty array
            line_spaces[max_space] = line_spaces.get(max_space, 0) + 1

        return
        #########################
        #### NOT IMPLEMENTED ####
        'Sort page into regions and columns'
        self.regions: list[Region] = []
        if not self.elements:
            return
        for i, x in enumerate(self.elements):
            x.idx = i
        current_region = Region(self.opts, self.log)
        processed: set[PageElement] = set()
        for x in self.elements:
            if x in processed:
                continue
            elems = set(self.find_elements_in_row_of(x))
            columns = self.sort_into_columns(x, elems)
            processed.update(elems)
            if not current_region.contains(columns):
                self.regions.append(current_region)
                current_region = Region(self.opts, self.log)
            current_region.add(columns)
        if not current_region.is_empty:
            self.regions.append(current_region)

        if self.opts.verbose > 2:
            self.debug_dir = f'page-{self.number}'
            os.mkdir(self.debug_dir)
            self.dump_regions('pre-coalesce')

        self.coalesce_regions()
        if self.opts.verbose > 2:
            self.dump_regions('post-coalesce')

    def dump_regions(self, fname: str) -> None:
        fname = 'regions-' + fname + '.txt'
        with open(os.path.join(self.debug_dir, fname), 'w', encoding='utf-8') as f:
            f.write(f'Page #{self.number}\n\n')
            for region in self.regions:
                region.dump(f)

    def coalesce_regions(self) -> None:
        # find contiguous sets of small regions
        # absorb into a neighboring region (prefer the one with number of cols
        # closer to the avg number of cols in the set, if equal use larger
        # region)
        found = True
        absorbed: set[Region] = set()
        processed: set[Region] = set()
        while found:
            found = False
            for i, region in enumerate(self.regions):
                if region in absorbed:
                    continue
                if region.is_small and region not in processed:
                    found = True
                    processed.add(region)
                    regions = [region]
                    end = i + 1
                    for j in range(i + 1, len(self.regions)):
                        end = j
                        if self.regions[j].is_small:
                            regions.append(self.regions[j])
                        else:
                            break
                    prev_region = None if i == 0 else i - 1
                    next_region = end if end < len(self.regions) and self.regions[end] not in regions else None
                    absorb_at = 'bottom'
                    if prev_region is None and next_region is not None:
                        absorb_into = next_region
                        absorb_at = 'top'
                    elif next_region is None and prev_region is not None:
                        absorb_into = prev_region
                    elif prev_region is None and next_region is None:
                        if len(regions) > 1:
                            absorb_into = i
                            regions = regions[1:]
                        else:
                            absorb_into = None
                    else:
                        assert prev_region is not None and next_region is not None
                        absorb_into = prev_region
                        if self.regions[next_region].line_count >= self.regions[prev_region].line_count:
                            avg_column_count = sum(len(r.columns) for r in regions) / float(len(regions))
                            if self.regions[next_region].line_count > self.regions[prev_region].line_count or abs(
                                avg_column_count - len(self.regions[prev_region].columns)
                            ) > abs(avg_column_count - len(self.regions[next_region].columns)):
                                absorb_into = next_region
                                absorb_at = 'top'
                    if absorb_into is not None:
                        self.regions[absorb_into].absorb_regions(regions, absorb_at)
                        absorbed.update(regions)
        for region in absorbed:
            self.regions.remove(region)

    def sort_into_columns(self, elem: PageElement, neighbors: set[PageElement]) -> list[Column]:
        neighbors.add(elem)
        sorted_neighbors: list[PageElement] = sorted(neighbors, key=attrgetter('left'))
        if self.opts.verbose > 3:
            self.log.debug('Neighbors:', [x.to_html() for x in sorted_neighbors])
        columns = [Column()]
        columns[0].add(elem)
        for x in sorted_neighbors:
            added = False
            for c in columns:
                if c.contains(x):
                    c.add(x)
                    added = True
                    break
            if not added:
                columns.append(Column())
                columns[-1].add(x)
                columns.sort(key=attrgetter('left'))
        return columns

    def find_elements_in_row_of(self, x: PageElement) -> Iterator[PageElement]:
        interval = Interval(x.top, x.top + YFUZZ * (self.average_text_height))
        h_interval = Interval(x.left, x.right)
        for y in self.elements[x.idx : x.idx + 15]:
            if y is not x:
                y_interval = Interval(y.top, y.bottom)
                x_interval = Interval(y.left, y.right)
                if interval.intersection(y_interval).width > 0.5 * self.average_text_height and x_interval.intersection(h_interval).width <= 0:
                    yield y

    def update_font_sizes(self, stats: DocStats) -> None:
        # Font sizes start as pixels/points, but em is more useful
        for text in self.texts:
            text.font_size_em = text.start_font_size_em = self.font_map[text.font.id].size_em
            if text.font_size_em not in {0.0, 1.0}:
                text.raw = f'<span style="font-size:{text.font_size_em!s}em">{text.raw}</span>'

    def second_pass(self, stats: DocStats, opts: Values) -> None:

        # If there are alternating pages, pick the left and indent for this one
        if self.odd_even:
            self.stats_left_min = stats.left_min_odd
            self.stats_left_max = stats.left_max_odd
            self.stats_indent_min = stats.indent_min_odd
            self.stats_indent_max = stats.indent_max_odd
            self.stats_right = stats.right  # Needs work
            self.stats_common_lefts = stats.common_lefts_odd
        else:
            self.stats_left_min = stats.left_min_even
            self.stats_left_max = stats.left_max_even
            self.stats_indent_min = stats.indent_min_even
            self.stats_indent_max = stats.indent_max_even
            self.stats_right = stats.right  # Needs work
            self.stats_common_lefts = stats.common_lefts_even
        self.stats_margin_px = stats.margin_px

        # Join lines to form paragraphs
        self.coalesce_paras(stats)

        self.check_centered(stats)

        # Join paragraphs that continue from one column to the next
        self.merge_columns(stats)

        # self.elements = list(self.texts)
        # for img in page.xpath('descendant::img'):
        #     self.elements.append(Image(img, self.opts, self.log, idc))
        # self.elements.sort(cmp=lambda x,y:cmp(x.top, y.top))

        return
        # NOT IMPLEMENTED
        'Locate paragraph boundaries in each column'
        for region in self.regions:
            region.collect_stats()
            region.linearize()

    def to_html(self, follows_heading: bool = False) -> list[str]:
        # If ans.append is used, newlines are inserted between each element
        ans: list[str] = []
        # Whether the last element output is an h1 or h2, which is so across
        # pages when follows_heading is True
        prev_heading = follows_heading
        iind = 0
        itop = 0
        ilen = len(self.imgs)
        for text in self.texts:
            if iind < ilen:
                itop = self.imgs[iind].top
            else:
                itop = 999999
            if itop <= text.top:
                ans.append('<p')
                if self.imgs[iind].align == 'C':
                    ans[-1] += ' style="text-align:center"'
                if self.id_used == 0:
                    self.id_used = 1
                    ans[-1] += f' id="page_{self.number}"'
                ans[-1] += '>'
                ans[-1] += self.imgs[iind].to_html()
                ans[-1] += '</p>'
                iind += 1
                prev_heading = False
            if text.blank_line_before > 0:
                ans.append('<p style="text-align:center">&#160;</p>')
                prev_heading = False
            ans.append(f'<{text.tag}')
            is_heading = text.tag in ('h1', 'h2')
            # The class lets calibre find a heading of the layout, in any
            # language, as a chapter for the Table of Contents. Not for a
            # heading right after another one, such as the author after the
            # title, as calibre puts a page break before every chapter, and
            # keeps adjacent headings together only when they are not chapters
            if is_heading and not prev_heading:
                ans[-1] += ' class="chapter"'
            prev_heading = is_heading
            # Should be only for Headings, but there is no guarantee that the heading will be recognised
            # So put in an ID once per page in case the Contents references it
            #   and  text.tag[0] == 'h'
            if self.id_used == 0:
                self.id_used = 1
                ans[-1] += f' id="page_{self.number}"'
            if text.align == 'C':
                ans[-1] += ' style="text-align:center"'
            elif text.align == 'R':
                ans[-1] += ' style="text-align:right"'
            elif text.indented > 0:
                ans[-1] += ' style="text-indent:'
                ans[-1] += str(text.indented)
                # ans[-1] += '1'
                ans[-1] += 'em"'
            # The margins need more work.  e.g. can have indented + left + right
            elif text.margin_left > 0:
                ans[-1] += ' style="margin-left:'
                ans[-1] += str(text.margin_left)
                ans[-1] += 'em"'
            elif text.margin_right > 0:
                ans[-1] += ' style="margin-right:'
                ans[-1] += str(text.margin_right)
                ans[-1] += 'em"'
            ans[-1] += '>'
            ans[-1] += text.to_html()
            ans[-1] += f'</{text.tag}>'  # Closing tag
            if text.blank_line_after > 0:
                ans.append('<p style="text-align:center">&#160;</p>')
                prev_heading = False

        # Any remaining images
        while iind < ilen:
            ans.append('<p')
            if self.imgs[iind].align == 'C':
                ans[-1] += ' style="text-align:center"'
            if self.id_used == 0:
                self.id_used = 1
                ans[-1] += f' id="page_{self.number}"'
            ans[-1] += '>'
            ans[-1] += self.imgs[iind].to_html()
            ans[-1] += '</p>'
            iind += 1

        return ans


def page_edge(counts: dict[float, int], from_left: bool) -> float | None:
    # The outermost position with enough lines is the edge, because on a page of dialogue the most common left is the indent
    total = sum(counts.values())
    # A page with a few lines, such as a title page, tells nothing about its edges
    if total < PAGE_EDGE_MIN_PAGE_LINES:
        return None
    enough = max(PAGE_EDGE_MIN_LINES, PAGE_EDGE_MIN_FRACTION * total)
    for k in sorted(counts, reverse=not from_left):
        near = [x for x in counts if abs(x - k) <= SAME_INDENT]
        if sum(counts[x] for x in near) >= enough:
            return max(near, key=lambda x: (counts[x], -x if from_left else x))
    return None


def page_edges(page: _Element) -> tuple[float | None, float | None, dict[float, int]]:
    lefts: dict[float, int] = {}
    rights: dict[float, int] = {}
    for t in page.xpath('descendant::text'):
        # Page() drops text of only spaces, so spaces tell nothing about the edges
        if not ''.join(t.itertext()).strip():
            continue
        left = float(t.get('left', 0))
        k = round(left)
        lefts[k] = lefts.get(k, 0) + 1
        k = round(left + float(t.get('width', 0)))
        rights[k] = rights.get(k, 0) + 1
    return page_edge(lefts, True), page_edge(rights, False), lefts


def lower_median(values: list[float]) -> float:
    # With an even number of pages, the upper median can be the margin of a moved page
    return sorted(values)[(len(values) - 1) // 2]


def align_page_margins(root: _Element) -> list[tuple[int, float]]:
    # OCR programs move the text of each scanned page a little to the side, so no page fits the margin and indent of the book.
    # Returns the number of each page that was moved and how far.
    moved: list[tuple[int, float]] = []
    edges: dict[_Element, tuple[float, float | None, dict[float, int]]] = {}
    for page in root.xpath('//page'):
        margin, right, lefts = page_edges(page)
        if margin is not None:
            edges[page] = margin, right, lefts
    margins: dict[int, float] = {}
    rights: dict[int, float] = {}
    gaps: dict[int, float] = {}
    for parity in (0, 1):
        pages = {page: v for page, v in edges.items() if int(page.get('number', 0)) % 2 == parity}
        if len(pages) < PAGE_MIN_PAGES_PER_SIDE:
            continue
        margins[parity] = lower_median([margin for margin, _, _ in pages.values()])
        page_rights = [right for _, right, _ in pages.values() if right is not None]
        if page_rights:
            rights[parity] = lower_median(page_rights)
        # The paragraph indent is the nearest left to the right of the margin of each page, and the median of those of all pages
        page_gaps = []
        for page, (margin, _, lefts) in pages.items():
            (width,) = float_attrs(page, 'width')
            right_of_margin = [k - margin for k in sorted(lefts) if SAME_INDENT < k - margin <= PAGE_INDENT_MAX_FRACTION * width]
            if right_of_margin:
                page_gaps.append(right_of_margin[0])
        if page_gaps:
            gaps[parity] = lower_median(page_gaps)
    for page, (margin, right, lefts) in edges.items():
        parity = int(page.get('number', 0)) % 2
        if parity not in gaps:
            continue
        shift = margins[parity] - margin
        page_left, width = float_attrs(page, 'left', 'width')
        if abs(shift) <= SAME_INDENT or abs(shift) > MAX_PAGE_SHIFT * width:
            continue
        # A page inserted into or removed from a scan swaps recto and verso, so a page at the margin of the other side stays
        other = margins.get(1 - parity)
        if other is not None and abs(margins[parity] - other) > SWAPPED_SIDES_MIN_DIFFERENCE and abs(margin - other) <= SAME_INDENT:
            continue
        # A page of dialogue has few lines at the margin of the book, but these lines show that the page stays in place
        if sum(c for k, c in lefts.items() if abs(k - margins[parity]) <= SAME_INDENT) >= PAGE_LEFT_MIN_LINES:
            continue
        # A moved page moves its right edge as far as its left, but a block indented on the left, such as a quote, a letter
        # or verse, keeps the right edge of the book, is indented on the right too or has no clear right edge
        if right is None or parity not in rights or abs(right + shift - rights[parity]) > SAME_INDENT:
            continue
        # A moved scan page has its own margin and indent, but a page of only indented text, such as a letter, has not
        if sum(c for k, c in lefts.items() if abs(k - (margin + gaps[parity])) <= SAME_INDENT) < PAGE_LEFT_MIN_LINES:
            continue
        texts = [t for t in page.xpath('descendant::text') if ''.join(t.itertext()).strip()]
        # Page() drops text that starts outside the page, so the page stays if a move puts the start of some text there
        if any(not page_left <= float(t.get('left', 0)) + shift <= page_left + width for t in texts):
            continue
        for e in page.xpath('descendant::text'):
            e.set('left', str(float(e.get('left', 0)) + shift))
        # An image of the whole scanned page fills the page, so it cannot move with the text, but a figure on the page does
        for e in page.xpath('descendant::image'):
            left, image_width = float_attrs(e, 'left', 'width')
            if page_left <= left + shift and left + shift + image_width <= page_left + width:
                e.set('left', str(left + shift))
        moved.append((int(page.get('number', 0)), shift))
    return moved


DEFAULT_TITLE = 'Converted Ebook'


def html_title(pdf_path: str) -> str:
    """
    The title of the generated HTML: the name of the PDF file without its folders, as they can name the user or other
    private places. The command line is not used, as the conversion does not always run from it.
    """
    if not pdf_path:
        return DEFAULT_TITLE
    # The GUI converts a copy of the book in the calibre temporary folder, whose random name means nothing
    path, temp = os.path.abspath(pdf_path), os.path.abspath(base_dir())
    try:
        in_temp = os.path.commonpath((path, temp)) == temp
    except ValueError:  # Paths on different drives on Windows
        in_temp = False
    if in_temp:
        return DEFAULT_TITLE
    name = os.path.basename(path)
    # A file named only .pdf has no stem, and a leading dot only hides the file
    stem = name[:-4] if name.lower().endswith('.pdf') else os.path.splitext(name)[0]
    return stem.lstrip('.').strip() or DEFAULT_TITLE


class PDFDocument:
    def __init__(self, xml: bytes, opts: Values, log: Log, pdf_path: str = '') -> None:
        from calibre.utils.xml_parse import safe_xml_fromstring
        # from calibre.rpdb import set_trace;  set_trace()

        self.opts, self.log, self.pdf_path = opts, log, pdf_path
        # The spelling dictionary for the language of the document, if any,
        # see spelling_dictionary()
        self.dictionary_searched = False
        self.recognized_by_dictionary: Callable[[str], bool] | None = None
        # The locale of that dictionary, to find the hyphenation rules of the
        # language, see hyphenation_dictionary()
        self.dictionary_locale: DictionaryLocale | None = None
        self.hyphenation_searched = False
        self.hyphenation_rules: object | None = None

        # Check for a testable value
        if self.opts.pdf_header_regex is None:
            self.opts.pdf_header_regex = ''  # Do nothing
        if self.opts.pdf_footer_regex is None:
            self.opts.pdf_footer_regex = ''  # Do nothing

        self.root = safe_xml_fromstring(xml)
        idc = iter(range(sys.maxsize))
        self.stats = DocStats()

        self.fonts: list[Font] = []

        self.font_map: FontMap = {}

        for spec in self.root.xpath('//fontspec'):
            self.fonts.append(Font(spec))
            self.font_map[self.fonts[-1].id] = self.fonts[-1]

        for num, shift in align_page_margins(self.root):
            self.log.debug(f'Moved page {num} by {shift:g} to the margin of the other pages of its side')
        self.pages: list[Page] = []
        for page in self.root.xpath('//page'):
            page = Page(page, self.font_map, opts, log, idc)
            self.pages.append(page)

        self.tops: dict[float, int] = {}
        self.indents_odd: dict[float, int] = {}
        self.indents_even: dict[float, int] = {}
        self.first_line_indents_odd: dict[tuple[float, float], int] = {}
        self.first_line_indents_even: dict[tuple[float, float], int] = {}
        self.line_spaces: dict[float, int] = {}
        self.body_line_spaces: dict[float, int] = {}
        self.bottoms: dict[float, int] = {}
        self.rights: dict[float, int] = {}
        self.font_sizes: dict[int, int] = {}

        self.collect_font_statistics()

        # Create lines for pages and remove headers/footers etc.
        for page in self.pages:
            page.document_font_stats = cast('FontSizeStats', self.font_size_stats)
            # This processes user-supplied regex for header/footer
            page.create_page_format(self.stats, self.opts)

        # Need to work out the header/footer automatically if opt < 0
        auto_header, auto_footer = self.opts.pdf_header_skip < 0, self.opts.pdf_footer_skip < 0
        if auto_header or auto_footer:
            self.find_header_footer()

        # Remove any header/footer
        if self.opts.pdf_header_skip > 0 or self.opts.pdf_footer_skip > 0:
            self.remove_header_footer()
        self.remove_running_heads(auto_header, auto_footer)
        self.remove_repeated_heads(auto_header, auto_footer)

        # Work out document dimensions from page format
        for page in self.pages:
            page.find_margins(
                self.tops,
                self.indents_odd if page.odd_even else self.indents_even,
                self.first_line_indents_odd if page.odd_even else self.first_line_indents_even,
                self.line_spaces,
                self.body_line_spaces,
                self.bottoms,
                self.rights,
            )

        self.setup_stats()

        # Joins lines etc. into paragraphs
        prev_page: Page | None = None
        for page in self.pages:
            page.starts_mid_sentence = prev_page is not None and prev_page.ends_mid_sentence
            page.second_pass(self.stats, self.opts)
            prev_page = page

        # Join paragraphs across page boundaries
        self.merge_pages(idc)

        # Remove the hyphens of words split over two lines, and join large
        # initial letters to the rest of their words
        self.dehyphenate()
        self.join_initials()

        # self.linearize()
        self.render()
        self.generate_toc()

    def generate_toc(self) -> None:
        from calibre.ebooks.oeb.polish.toc import TOC, create_ncx

        root_toc_node = TOC()
        count = [0]

        def process_node(node: _Element, toc: TOC) -> None:
            for child in node.iterchildren('*'):
                if child.tag == 'outline':
                    parent = toc.children[-1] if toc.children else toc
                    process_node(child, parent)
                elif child.text:
                    page = child.get('page', '1')
                    toc.add(child.text, 'index.html', f'page_{page}')
                    count[0] += 1

        for outline in self.root.xpath('./outline'):
            if self.pdf_path:
                from calibre.ebooks.pdf.pdftohtml import resolve_outline_pages

                resolve_outline_pages(outline, self.pdf_path, self.log.warn)
            process_node(outline, root_toc_node)
        if count[0] > 2:
            root = create_ncx(root_toc_node, (lambda x: x), 'pdftohtml', 'en', 'pdftohtml')
            with open('toc.ncx', 'wb') as f:
                f.write(etree.tostring(root, pretty_print=True, with_tail=False, encoding='utf-8', xml_declaration=True))

    def collect_font_statistics(self) -> None:
        self.font_size_stats: dict[float, float] = {}
        total_chars = monospace_chars = 0
        for p in self.pages:
            for sz in p.font_size_stats:
                chars = p.font_size_stats[sz]
                if sz not in self.font_size_stats:
                    self.font_size_stats[sz] = 0
                self.font_size_stats[sz] += chars

            for text in p.texts:
                font = int(cast('str', text.font.id))  # pdftohtml always outputs fontspec ids
                self.font_sizes[font] = self.font_sizes.get(font, 0) + 1
                chars = len(text.text_as_string)
                total_chars += chars
                if text.monospace:
                    monospace_chars += chars
        self.stats.monospace_body = monospace_chars > total_chars / 2

        self.font_size_stats = FontSizeStats(self.font_size_stats)

        # Find most popular font so that will be treated as 1em
        fcount = f_ind = 0
        for f in self.font_sizes:
            if fcount < self.font_sizes[f]:
                fcount = self.font_sizes[f]
                f_ind = f

        if len(self.fonts) > 0:
            self.stats.font_size = self.fonts[f_ind].size
        else:
            self.stats.font_size = 12.0
        # 1em of a 12pt font is about 16px.  Save for indentation/margin setting
        self.stats.margin_px = max(self.stats.font_size * 16.0 / 12.0, 1.0)  # Ensure never zero

        for f in self.fonts:
            f.size_em = round(f.size / self.stats.font_size, 2)

    def setup_stats(self) -> None:
        # Line and paragraph spacing are properties of the body text. Gaps
        # between lines of other sizes (code listings, captions, footnotes)
        # can be frequent enough to be taken for the paragraph gap, and then
        # swapped in as the line gap, splitting every body line into its own
        # paragraph. So use only the gaps between body text lines, unless there
        # are too few of them, for example, when most body text lines contain
        # some text in a larger font.
        body_count = sum(self.body_line_spaces.values())
        use_body = body_count > 0 and body_count >= BODY_LINE_SPACES_FRACTION * sum(self.line_spaces.values())
        line_spaces = self.body_line_spaces if use_body else self.line_spaces

        # Find (next) most popular indent
        def find_indent(indents: dict[float, int]) -> float:
            # The most common left, the smaller of equally common ones
            icount: int = 0
            ioffset: float = 0
            for i, ii in indents.items():
                if ii > 0 and (icount < ii or (icount == ii and i < ioffset)):
                    icount = ii
                    ioffset = i
            return ioffset

        def indent_cluster(indents: dict[float, int]) -> tuple[float, float, int]:
            # The most common left and those close to it, which are hidden so
            # that they are not found again. Returns the smallest and largest
            # left of the cluster and the number of lines in it.
            mode = find_indent(indents)
            low = high = mode
            count = 0
            for k, kc in indents.items():
                if kc > 0 and abs(mode - k) <= SAME_INDENT:
                    low, high = min(low, k), max(high, k)
                    count += kc
                    indents[k] = -kc  # Ensure not found again
            return low, high, count

        def set_indents(indents: dict[float, int], first_line_indents: dict[tuple[float, float], int], odd_even: int) -> None:
            all_indents = indents.copy()
            # Find most popular left so that will be treated as left of page
            left_k, left_k1, left_c = indent_cluster(indents)

            # The indent of paragraphs is the most common left of their first
            # lines, those followed by a line at the left margin. Code,
            # quotations, lists and the like can be more common than those,
            # so they are only used if they are most of the lines at that left,
            # otherwise there are no indented paragraphs to tell from them.
            first_lines: dict[float, int] = {}
            for (k, following), c in first_line_indents.items():
                if k > left_k1 + SAME_INDENT and left_k - SAME_INDENT <= following <= left_k1 + SAME_INDENT:
                    first_lines[k] = first_lines.get(k, 0) + c
            first_k = first_k1 = 0.0
            if first_lines:
                first_k, first_k1, first_c = indent_cluster(first_lines)
                lines_c = sum(c for k, c in all_indents.items() if first_k <= k <= first_k1)
                if first_c < FIRST_LINE_INDENT_MIN_COUNT or first_c < FIRST_LINE_INDENT_MIN_FRACTION * lines_c:
                    first_k = first_k1 = 0
            if first_k:
                indent_k, indent_k1 = first_k, first_k1
            else:
                # Find second most popular left so that will be treated as indent
                indent_k, indent_k1, indent_c = indent_cluster(indents)

                # Find third most popular left as that might actually be the indent
                # if between left and current and occurs a reasonable number of times.
                third_k, third_k1, third_c = indent_cluster(indents)

                # Is this to be used?
                if third_k > 0 and third_k < indent_k and third_k > left_k and third_c > indent_c / 2:
                    # The unusual case. The third ones found are to be used
                    indent_k = third_k
                    indent_k1 = third_k1

            # Check that we have data in variables
            if not indent_k:
                # Nothing for indent, so make it beyond left
                # otherwise left will appear to be the indent
                indent_k = indent_k1 = left_k1 + SAME_INDENT + 1

            # For safety, check left and indent are in the right order
            if left_k > indent_k:
                l = left_k
                l1 = left_k1
                left_k = indent_k
                left_k1 = indent_k1
                indent_k = l
                indent_k1 = l1

            if odd_even:
                # Min left value
                self.stats.left_min_odd = left_k
                # Max left value
                if left_k1:
                    self.stats.left_max_odd = left_k1
                else:
                    self.stats.left_max_odd = left_k
                # Min indent value
                self.stats.indent_min_odd = indent_k
                # Max indent value
                if indent_k1:
                    self.stats.indent_max_odd = indent_k1
                else:
                    self.stats.indent_max_odd = indent_k
            else:
                # Min left value
                self.stats.left_min_even = left_k
                # Max left value
                if left_k1:
                    self.stats.left_max_even = left_k1
                else:
                    self.stats.left_max_even = left_k
                # Min indent value
                self.stats.indent_min_even = indent_k
                # Max indent value
                if indent_k1:
                    self.stats.indent_max_even = indent_k1
                else:
                    self.stats.indent_max_even = indent_k

        # Find most popular top so that will be treated as top of page
        tcount = 0
        for t in self.tops:
            if tcount < self.tops[t]:
                tcount = self.tops[t]
                self.stats.top = t

        # Some PDFs have alternating pages with different lefts/indents.
        # Always separate odd and even, though they are usually the same.
        # Find most left/indent for odd pages
        for lefts, common in ((self.indents_odd, self.stats.common_lefts_odd), (self.indents_even, self.stats.common_lefts_even)):
            common.extend(k for k, c in lefts.items() if c >= COMMON_LEFT_MIN_COUNT)
        set_indents(self.indents_odd, self.first_line_indents_odd, 1)
        # Find most left/indent for even pages
        set_indents(self.indents_even, self.first_line_indents_even, 0)

        # Find farthest right so that will be treated as page right
        ## SHOULD DO RIGHT2 as well
        rcount = 0
        for r in self.rights:
            if rcount < r:
                rcount = r
                self.stats.right = r

        # Do something about left and right margin values
        # They need the same sort of treatment as indents
        # self.stats.margin_left = 0
        # self.stats.margin_right = 0

        # Some PDFs have no indentation of paragraphs.
        # In this case, any value for indent is random.
        # Assume that at least 20% of lines would be indented
        # or that indent offset will be < 10% of line width
        if self.stats.indent_min_odd - self.stats.left_min_odd > (self.stats.right - self.stats.left_min_odd) * 0.10:  # 10%
            self.stats.indent_min_odd = self.stats.indent_max_odd = self.stats.left_min_odd
            # Assume for both if self.stats.indent_min_even - self.stats.left_min_even > (self.stats.right - self.stats.left_min_even) * 0.10:    # 10%
            self.stats.indent_min_even = self.stats.indent_max_even = self.stats.left_min_even

        self.stats.line_space, self.stats.para_space = line_and_para_space(line_spaces)

        # Find the max bottom so that will be treated as bottom of page
        # Or most popular bottom?  Or the max used value within 10% of max value?
        bcount = 0
        for b in self.bottoms:
            if bcount < self.bottoms[b]:  # ruff: ignore[if-stmt-min-max]
                # and b > self.stats.bottom*0.9:
                bcount = self.bottoms[b]
            self.stats.bottom = max(self.stats.bottom, b)

    def find_header_footer(self) -> None:
        # If requested, scan first few pages for possible headers/footers

        if (self.opts.pdf_header_skip >= 0 and self.opts.pdf_footer_skip >= 0) or len(self.pages) < 2:
            # If doc is empty or 1 page, can't decide on any skips
            return

        scan_count = PAGE_SCAN_COUNT
        head_text = [''] * LINE_SCAN_COUNT
        head_match = [0] * LINE_SCAN_COUNT
        head_match1 = [0] * LINE_SCAN_COUNT
        head_match2 = [0] * LINE_SCAN_COUNT
        head_page = 0
        head_skip = 0
        foot_text = [''] * LINE_SCAN_COUNT
        foot_match = [0] * LINE_SCAN_COUNT
        foot_match1 = [0] * LINE_SCAN_COUNT
        foot_match2 = [0] * LINE_SCAN_COUNT
        foot_page = 0
        foot_skip = 0
        # xxx nn xxx nn  or nn xxx  or just a number or roman numerals
        pagenum_text = r'(.*\d+\s+\w+\s+\d+.*)|(\s*\d+\s+.*)|(^\s*(\d+|[ivxlcIVXLC]+)\s*$)'
        # For line ending nn, is the preceding text constant
        fixed_text = r'(^.+[^0-9])\d+\s*$'
        fixed_head = ''
        fixed_foot = ''

        pages_to_scan = scan_count
        # Note that a line may be in more than 1 part
        # e.g. Page 1 of 6 ... DocName.pdf
        # so maybe should merge first 2 lines if same top
        # Ditto last 2 lines
        # Maybe should do more than 2 parts
        for page_idx, page in enumerate(self.pages):
            if self.opts.pdf_header_skip < 0 and len(page.texts) > 0:
                # There is something at the top of the page
                for head_ind in range(LINE_SCAN_COUNT):
                    if len(page.texts) < head_ind + 1 or page.texts[head_ind].top > page.height / 2:
                        break  # Short page
                    t = page.texts[head_ind].text_as_string
                    # if len(page.texts) > 1 and page.texts[0].top == page.texts[1].top:
                    #     t += ' ' + page.texts[1].text_as_string
                    if len(head_text[head_ind]) == 0:
                        head_text[head_ind] = t
                    elif head_text[head_ind] == t:
                        head_match[head_ind] += 1
                        if head_page == 0:
                            head_page = page_idx
                    elif re.match(pagenum_text, t) is not None:
                        # Look for page count of format 'n xxx n'
                        head_match1[head_ind] += 1
                        if head_page == 0:
                            head_page = page_idx
                    else:
                        # Look for text of format 'constant nn'
                        f = re.match(fixed_text, t)
                        if f and f.group(1):
                            if not fixed_head:
                                fixed_head = f.group(1)
                            elif fixed_head == f.group(1):
                                head_match2[head_ind] += 1
                                if head_page == 0:
                                    head_page = page_idx

            if self.opts.pdf_footer_skip < 0 and len(page.texts) > 0:
                # There is something at the bottom of the page
                for foot_ind in range(LINE_SCAN_COUNT):
                    if len(page.texts) < foot_ind + 1 or page.texts[-foot_ind - 1].top < page.height / 2:
                        break  # Short page
                    t = page.texts[-foot_ind - 1].text_as_string
                    # if len(page.texts) > 1 and page.texts[-1].top == page.texts[-2].top:
                    #     t += ' ' + page.texts[-2].text_as_string
                    if len(foot_text[foot_ind]) == 0:
                        foot_text[foot_ind] = t
                    elif foot_text[foot_ind] == t:
                        foot_match[foot_ind] += 1
                        if foot_page == 0:
                            foot_page = page_idx
                    elif re.match(pagenum_text, t) is not None:
                        # Look for page count of format 'n xxx n'
                        foot_match1[foot_ind] += 1
                        if foot_page == 0:
                            foot_page = page_idx
                    else:
                        # Look for text of format 'constant nn'
                        f = re.match(fixed_text, t)
                        if f and f.group(1):
                            if not fixed_foot:
                                fixed_foot = f.group(1)
                            elif fixed_foot == f.group(1):
                                foot_match2[foot_ind] += 1
                                if foot_page == 0:
                                    foot_page = page_idx

            pages_to_scan -= 1
            if pages_to_scan < 1:
                break

        if pages_to_scan > 0:
            # Doc is shorter than scan_count
            pages_to_scan = scan_count - pages_to_scan  # Number scanned
        else:
            # All required pages scanned
            pages_to_scan = scan_count
        pages_to_scan /= 2  # Are at least half matching?

        head_ind = 0
        for i in range(LINE_SCAN_COUNT):
            if head_match[i] > pages_to_scan or head_match1[i] > pages_to_scan or head_match2[i] > pages_to_scan:
                head_ind = i  # Remember the last matching line
        if len(self.pages[head_page].texts) > head_ind and (
            head_match[head_ind] > pages_to_scan or head_match1[head_ind] > pages_to_scan or head_match2[head_ind] > pages_to_scan
        ):
            t = self.pages[head_page].texts[head_ind]
            head_skip = t.top + t.height + 1

        foot_ind = 0
        for i in range(LINE_SCAN_COUNT):
            if foot_match[i] > pages_to_scan or foot_match1[i] > pages_to_scan or foot_match2[i] > pages_to_scan:
                foot_ind = i  # Remember the last matching line
        if len(self.pages[foot_page].texts) > foot_ind and (
            foot_match[foot_ind] > pages_to_scan or foot_match1[foot_ind] > pages_to_scan or foot_match2[foot_ind] > pages_to_scan
        ):
            t = self.pages[foot_page].texts[-foot_ind - 1]
            foot_skip = t.top - 1

        if head_skip > 0:
            self.opts.pdf_header_skip = head_skip
        if foot_skip > 0:
            self.opts.pdf_footer_skip = foot_skip

    def remove_running_heads(self, header: bool, footer: bool) -> None:
        """
        Remove lines at the top or bottom of pages that contain the page
        number, such as the running heads of books, which can change from
        page to page, for example with the chapter title, so they are not
        found by find_header_footer(). They are recognised by the number
        being at the start or end of a short line outside the area of the
        page where the body text usually is, and differing from the position
        of its page in the document by the same amount on many pages, whether
        at the top or the bottom of the page, as books often have page
        numbers at the bottom of pages starting chapters, and at the top of
        the others.
        """
        # (page index, page, the texts of the line, whether at the top, page number)
        candidates: list[tuple[int, Page, list[Text], bool, int]] = []
        body_tops: dict[float, int] = {}
        body_bottoms: dict[float, int] = {}
        for idx, page in enumerate(self.pages):
            if not page.texts:
                continue
            ends: list[tuple[bool, list[Text]]] = []
            if header:
                top = min(t.top for t in page.texts)
                ends.append((True, [t for t in page.texts if abs(t.top - top) <= SAME_SPACE]))
            if footer:
                bottom = max(t.bottom for t in page.texts)
                ends.append((False, [t for t in page.texts if abs(t.bottom - bottom) <= SAME_SPACE]))
            in_candidates: set[int] = set()
            for at_top, line in ends:
                words = ' '.join(t.text_as_string for t in sorted(line, key=lambda t: t.left)).split()
                if not words or len(words) > RUNNING_HEAD_MAX_WORDS:
                    continue
                for word in {words[0], words[-1]}:
                    number = word.strip('-–—.,:;()[]|')
                    if number.isdecimal() and number.isascii():
                        candidates.append((idx, page, line, at_top, int(number)))
                        in_candidates.update(id(t) for t in line)
            # Where the body text of this page starts and ends
            body = [t for t in page.texts if id(t) not in in_candidates]
            if body:
                body_top, body_bottom = min(t.top for t in body), max(t.bottom for t in body)
                body_tops[body_top] = body_tops.get(body_top, 0) + 1
                body_bottoms[body_bottom] = body_bottoms.get(body_bottom, 0) + 1
        if not candidates:
            return
        # Where the body text usually starts and ends on pages
        usual_top = max(body_tops, key=lambda k: (body_tops[k], -k)) if body_tops else 0
        usual_bottom = max(body_bottoms, key=lambda k: (body_bottoms[k], k)) if body_bottoms else 0
        found: dict[int, list[tuple[Page, list[Text]]]] = {}
        for idx, page, line, at_top, number in candidates:
            if at_top and max(t.bottom for t in line) > usual_top:
                continue
            if not at_top and min(t.top for t in line) < usual_bottom:
                continue
            found.setdefault(number - idx, []).append((page, line))
        min_pages = max(RUNNING_HEAD_MIN_PAGES, RUNNING_HEAD_MIN_FRACTION * len(self.pages))
        for lines in found.values():
            if len({id(page) for page, line in lines}) >= min_pages:
                for page, line in lines:
                    for t in line:
                        if t in page.texts:
                            page.texts.remove(t)

    def dehyphenate(self) -> None:
        """
        Decide for each line that was joined to the next after a hyphen,
        whether the hyphen splits a word in two, and is removed, or is part of
        a hyphenated word, and is kept. The document itself is used as the
        dictionary, as it is in any language and has names and made up words,
        whichever of the word with and without the hyphen is found elsewhere
        in it is used. Words found in neither form are looked up in a spelling
        dictionary for the language of the document. A word that is not in the
        dictionary either, such as a name, is joined if another form of it,
        such as the same name with a different ending, is found elsewhere in
        the document and the hyphenation rules of the language allow a line to
        break it there. Otherwise the hyphen is kept.
        """
        texts = [t for page in self.pages for t in page.texts if any(j in t.raw or j in t.text_as_string for j in (HYPHEN_JOIN, HYPHEN_SPACE_JOIN))]
        if not texts:
            return
        # The words of the document, other than the parts of words split
        # over two lines, as they are what is being decided
        counts: dict[str, int] = {}
        for page in self.pages:
            for t in page.texts:
                # Soft hyphens inside words are not where words end
                for word in WORD.findall(SPLIT_WORD.sub(' ', t.text_as_string).replace(SOFT_HYPHEN, '')):
                    word = word.lower()
                    counts[word] = counts.get(word, 0) + 1
        decisions: dict[tuple[str, str], bool] = {}
        sorted_words: list[str] = []

        def other_form_in_document(word: str, split_at: int) -> bool:
            # See OTHER_FORM_ENDING
            stem = word[: max(split_at + 1, len(word) - OTHER_FORM_ENDING)]
            if len(stem) >= len(word) or len(stem) < OTHER_FORM_MIN_STEM:
                return False
            if not sorted_words:
                sorted_words.extend(sorted(counts))
            for i in range(bisect_left(sorted_words, stem), len(sorted_words)):
                w = sorted_words[i]
                if not w.startswith(stem):
                    break
                # Not an unrelated longer word with the same start
                if len(w) - len(stem) <= OTHER_FORM_MAX_EXTRA:
                    return True
            return False

        def is_name(first: str, second: str, recognized: Callable[[str], bool]) -> bool:
            # A word not in the dictionary, such as a name, see OTHER_FORM_ENDING.
            # Both parts being in the dictionary means a compound word.
            if not second[:1].islower() or (recognized(first) and recognized(second)):
                return False
            word = (first + second).lower()
            # Lowercasing can change the length of a word, making split_at wrong
            return len(word) == len(first) + len(second) and other_form_in_document(word, len(first)) and self.is_hyphenation_point(word, len(first))

        def remove_hyphen(first: str, second: str) -> bool:
            key = first, second
            ans = decisions.get(key)
            if ans is None:
                joined = counts.get((first + second).lower(), 0)
                hyphenated = counts.get(f'{first}-{second}'.lower(), 0) + counts.get(f'{first}\u2010{second}'.lower(), 0)
                if joined or hyphenated:
                    ans = joined > hyphenated
                else:
                    recognized = self.spelling_dictionary(counts)
                    ans = recognized is not None and (recognized(first + second) or is_name(first, second, recognized))
                decisions[key] = ans
            return ans

        for t in texts:
            # The decisions, in order, are made from the text, as markup in
            # the raw HTML can split the parts of the word anywhere. The hyphen
            # before each mark in the text and the HTML is kept or removed.
            keep = [
                # See SOFT_HYPHEN
                m.group(2) != SOFT_HYPHEN and (m.group(1) is None or m.group(5) is None or not remove_hyphen(m.group(1), m.group(5)))
                for m in SPLIT_WORD_AT_JOIN.finditer(t.text_as_string)
            ]
            t.text_as_string = resolve_hyphen_joins(t.text_as_string, keep)
            if len(HYPHEN_AT_JOIN.findall(t.raw)) == len(keep):
                t.raw = resolve_hyphen_joins(t.raw, keep)
            else:
                t.raw = resolve_hyphen_joins(t.raw, [])

    def join_initials(self) -> None:
        """
        Decide for each large initial letter whether it is the first letter of
        the word after it, as the "I" of "In", or a word by itself, as the "I"
        of "I am", using the words of the document. A letter that is never a
        word by itself in the document starts the word after it. Otherwise it
        does if the word with it is more common in the document than the word
        without it, or if they are equally common, unless only the word
        without it is in the spelling dictionary.
        """
        texts = [t for page in self.pages for t in page.texts if INITIAL_JOIN in t.raw or INITIAL_JOIN in t.text_as_string]
        if not texts:
            return
        counts: dict[str, int] = {}
        for page in self.pages:
            for t in page.texts:
                for word in WHOLE_WORD.findall(INITIAL_WORD.sub(' ', t.text_as_string)):
                    word = word.lower()
                    counts[word] = counts.get(word, 0) + 1

        def joined(initial: str, rest: str) -> bool:
            if not counts.get(initial.lower()):
                return True
            with_initial, without = counts.get((initial + rest).lower(), 0), counts.get(rest.lower(), 0)
            if with_initial != without:
                return with_initial > without
            # Neither is more common, as when neither is used elsewhere in the
            # document, so if only one of them is a word, it is used, and
            # otherwise the rest of the word is taken to be a part of a word,
            # such as a name
            recognized = self.spelling_dictionary(counts)
            if recognized is not None and recognized(rest) and not recognized(initial + rest):
                return False
            return True

        for t in texts:
            # The decisions, in order, made from the text, as the markup can
            # come between the initial and the rest of the word in any way
            separators = [
                '' if m is not None and joined(m.group(1)[-1], m.group(4)) else ' '
                for m in (INITIAL_WORD.match(t.text_as_string, max(0, i - 1)) for i in find_all(t.text_as_string, INITIAL_JOIN))
            ]
            t.text_as_string = replace_in_order(t.text_as_string, INITIAL_JOIN, separators)
            if t.raw.count(INITIAL_JOIN) == len(separators):
                t.raw = replace_in_order(t.raw, INITIAL_JOIN, separators)
            else:
                t.raw = t.raw.replace(INITIAL_JOIN, ' ')

    def spelling_dictionary(self, counts: dict[str, int]) -> Callable[[str], bool] | None:
        # The spelling dictionary that recognises the most of the common words
        # of the document, if it recognises most of them, as PDF files rarely
        # say what language they are in. Found the first time it is needed.
        if not self.dictionary_searched:
            self.dictionary_searched = True
            if (d := self.find_spelling_dictionary(counts)) is not None:
                self.recognized_by_dictionary, self.dictionary_locale = d.obj.recognized, d.primary_locale
        return self.recognized_by_dictionary

    def find_spelling_dictionary(self, counts: dict[str, int]) -> LoadedDictionary | None:
        from calibre.spell.dictionary import dictionary_recognizing_words

        sample = [w for w in sorted(counts, key=counts.__getitem__, reverse=True) if w.isalpha()][:DICTIONARY_SAMPLE_WORDS]
        return dictionary_recognizing_words(sample, DICTIONARY_MIN_RECOGNIZED, self.log)

    def hyphenation_dictionary(self) -> object | None:
        # The hyphenation rules for the language of the spelling dictionary,
        # loaded the first time they are needed
        if not self.hyphenation_searched and self.dictionary_locale is not None:
            self.hyphenation_searched = True
            lc, cc = self.dictionary_locale
            locale = f'{lc}_{cc}' if cc else lc
            try:
                from calibre.utils.hyphenation.hyphenate import dictionary_for_locale

                self.hyphenation_rules = dictionary_for_locale(locale)
            except Exception as e:
                self.log.warning(f'Could not load the hyphenation rules for {locale}: {e}')
            else:
                if self.hyphenation_rules is None:
                    self.log.debug(f'No hyphenation rules for {locale}, split words not in the dictionary keep their hyphen')
        return self.hyphenation_rules

    def is_hyphenation_point(self, word: str, split_at: int) -> bool:
        # Whether the hyphenation rules allow a break in the lowercase word
        # after its first split_at letters, see HYPHENATION_MIN_BEFORE
        if split_at < HYPHENATION_MIN_BEFORE or len(word) - split_at < HYPHENATION_MIN_AFTER:
            return False
        if (rules := self.hyphenation_dictionary()) is None:
            return False
        from calibre_extensions import hyphen

        try:
            parts = hyphen.simple_hyphenate(rules, word).split('=')
        except ValueError:
            return False  # A word needing non-standard hyphenation, with replacements
        return split_at in accumulate(map(len, parts[:-1]))

    def remove_repeated_heads(self, header: bool, footer: bool) -> None:
        """
        Remove running heads without page numbers, such as the title of a
        book or of its chapters, which changes from chapter to chapter, so
        they are not found by find_header_footer(). They are recognised by
        being a short line at the top or bottom of pages, outside the area of
        the page where the body text usually is, the same as on nearby pages.
        A heading at the top of a page starting a chapter is not on nearby
        pages, and a line of the body text is inside the body area.
        """
        # (at top, text) -> [(page index, the texts of the line)]
        lines: dict[tuple[bool, str], list[tuple[int, list[Text]]]] = {}
        for idx, page in enumerate(self.pages):
            if not page.texts:
                continue
            ends: list[tuple[bool, list[Text]]] = []
            if header:
                top = min(t.top for t in page.texts)
                ends.append((True, [t for t in page.texts if abs(t.top - top) <= SAME_SPACE]))
            if footer:
                bottom = max(t.bottom for t in page.texts)
                ends.append((False, [t for t in page.texts if abs(t.bottom - bottom) <= SAME_SPACE]))
            for at_top, line in ends:
                rest = [t for t in page.texts if t not in line]
                if not rest:
                    continue  # The only line of the page
                # A running head is set apart from the body by at least a line,
                # unlike, say, the headings of the columns of a table that
                # continues over several pages, which are just above its rows
                height = max(t.height for t in line)
                if at_top:
                    gap = min(t.top for t in rest) - max(t.bottom for t in line)
                else:
                    gap = min(t.top for t in line) - max(t.bottom for t in rest)
                if gap < height:
                    continue
                words = ' '.join(t.text_as_string for t in sorted(line, key=attrgetter('left'))).split()
                if words and len(words) <= RUNNING_HEAD_MAX_WORDS:
                    lines.setdefault((at_top, ' '.join(words)), []).append((idx, line))
        # The lines that are the same as on a nearby page
        repeated: list[tuple[bool, int, list[Text]]] = []
        for (at_top, text), occurrences in lines.items():
            if len(occurrences) < RUNNING_HEAD_MIN_PAGES:
                continue
            indices = [idx for idx, line in occurrences]
            near = [
                (idx, line)
                for i, (idx, line) in enumerate(occurrences)
                if (i > 0 and idx - indices[i - 1] <= REPEATED_HEAD_MAX_DISTANCE)
                or (i + 1 < len(indices) and indices[i + 1] - idx <= REPEATED_HEAD_MAX_DISTANCE)
            ]
            if len(near) >= RUNNING_HEAD_MIN_PAGES:
                repeated.extend((at_top, idx, line) for idx, line in near)
        if not repeated:
            return
        # Where the body text usually starts and ends on pages
        in_repeated = {id(t) for at_top, idx, line in repeated for t in line}
        body_tops: dict[float, int] = {}
        body_bottoms: dict[float, int] = {}
        for page in self.pages:
            body = [t for t in page.texts if id(t) not in in_repeated]
            if body:
                body_top, body_bottom = min(t.top for t in body), max(t.bottom for t in body)
                body_tops[body_top] = body_tops.get(body_top, 0) + 1
                body_bottoms[body_bottom] = body_bottoms.get(body_bottom, 0) + 1
        usual_top = max(body_tops, key=lambda k: (body_tops[k], -k)) if body_tops else 0
        usual_bottom = max(body_bottoms, key=lambda k: (body_bottoms[k], k)) if body_bottoms else 0
        for at_top, idx, line in repeated:
            if at_top and max(t.bottom for t in line) > usual_top:
                continue
            if not at_top and min(t.top for t in line) < usual_bottom:
                continue
            page = self.pages[idx]
            for t in line:
                if t in page.texts:
                    page.texts.remove(t)

    def remove_header_footer(self) -> None:
        # Remove any header/footer lines from all pages
        for page in self.pages:
            # If a text is removed, we need to restart the loop or what was the next will be skipped
            removed = True
            while removed:
                removed = False
                for t in page.texts:
                    if (self.opts.pdf_header_skip > 0 and t.top < self.opts.pdf_header_skip) or (
                        self.opts.pdf_footer_skip > 0 and t.top > self.opts.pdf_footer_skip
                    ):
                        page.texts.remove(t)
                        removed = True
                        break  # Restart loop

    def merge_pages(self, idc: Iterator[int]) -> None:
        # Check for pages that can be merged

        # When merging pages, assume short last lines mean no merge
        # BUT unfortunately there is no way to tell the difference
        # between a continuation of a paragraph and a 'section break'
        # if the previous page ends a sentence.
        # First, find the minimum text top and the maximum text bottom
        min_top = self.stats.top
        max_bottom = self.stats.bottom
        # The space at the end of a page that indicates there is no merge
        orphan_space = max_bottom - ORPHAN_LINES * self.stats.line_space
        # Keep a note of the position of the final line on the merged page
        save_bottom = 0
        # After merge, skip to this page
        pind = 0
        # If a page is merged, and removed, may need to remember it
        save_candidate = None

        # Now merge where bottom of one is within ORPHAN_LINES lines of max_bottom
        # and top of next is within a line of min_top
        # and margins correspond, and it's a normal paragraph
        merge_done = True
        while merge_done:
            merge_done = False  # A merge was done
            merged_page = None  # Page merged into previous
            candidate = save_candidate  # Lines close enough to the bottom that it might merge
            save_candidate = None
            while pind < len(self.pages):
                page = self.pages[pind]
                stats_left_min = page.stats_left_min
                # Do not merge if the next paragraph is indented
                if page.texts:
                    if candidate:
                        last_line = candidate.texts[-1]
                    # The continuation of a list item is at its hanging indent
                    continues_item = (
                        candidate is not None and last_line.hanging_left is not None and abs(page.texts[0].left - last_line.hanging_left) <= SAME_INDENT
                    )
                    if candidate and last_line.bottom > orphan_space and (page.texts[0].indented == 0 or continues_item):
                        merged_text = page.texts[0]
                        top = merged_text.top
                        # How much space in pixels was at the end of the last line?
                        # If the book is justified text, any space could mean end-of-para
                        # So, how to check for a justified book/page?
                        last_spare = candidate.right_margin - last_line.last_right  # Pixels
                        # How big is the first word on the next line?
                        # First word number of chars as pixels, zero means no merge
                        merged_len = first_word_length(merged_text.text_as_string) * merged_text.average_character_width
                        # Allow where the last line ends with or next line starts with lower case.
                        if re.match(r'.*[a-z,-]\s*$', last_line.text_as_string) is not None or re.match(r'^\s*[a-z,-]', merged_text.text_as_string) is not None:
                            merged_len = merged_text.right

                        # To use merged_len etc.
                        # Should not merge if speech where last ends 99 or 9 and next starts 66 or 6
                        if (
                            top <= min_top + page.average_text_height
                            and merged_text.tag == 'p'
                            and 'href=' not in merged_text.raw
                            and (merged_text.left < stats_left_min + merged_text.average_character_width or continues_item)
                            # Centered text such as an image caption or a heading is not part of a paragraph
                            and last_line.align != 'C'
                            and merged_text.align != 'C'
                            and not last_spare > merged_len
                            and not ('"float:right"' in last_line.raw and '"float:right"' in merged_text.raw)
                            and not adjacent_quotes(last_line.text_as_string, merged_text.text_as_string)
                        ):
                            merge_done = True
                            # We don't want to merge partial pages
                            # i.e. if this is the last line, preserve its top/bottom till after merge
                            if len(page.texts) == 1:
                                save_bottom = merged_text.bottom
                            else:
                                save_bottom = 0.0
                            # Update this page final top/bottom
                            merged_text.top = candidate.texts[-1].top + page.average_text_height
                            merged_text.bottom = merged_text.top + merged_text.height
                            merged_page = page
                            break
                        # If the next page starts below the top, add a blank line before the first line
                        # This must not be done after a merge as the top has moved
                        if page.texts[0].top > self.stats.top + self.stats.line_space:
                            page.texts[0].blank_line_after = 1
                        candidate = None
                    # Decide on whether merging is a good idea
                    # Non-indented paragraphs are a problem
                    # Do we have a short page?
                    last_line = page.texts[-1]
                    bottom = last_line.bottom
                    if bottom < orphan_space and (len(page.imgs) == 0 or page.imgs[-1].bottom < orphan_space):
                        # Force a new page.
                        # Avoid this if the next page starts with an image that wouldn't fit
                        if pind < len(self.pages) - 1:  # There is another page
                            if len(self.pages[pind + 1].imgs) == 0 or (
                                self.pages[pind + 1].imgs[0].height < orphan_space
                                and (len(self.pages[pind + 1].texts) == 0 or self.pages[pind + 1].texts[0].top > self.pages[pind + 1].imgs[0].top)
                            ):
                                page.page_break_after = True
                    elif re.match(r'.*[a-z,]\s*$', last_line.text_as_string) is not None or last_line.final_width > page.unwrap_width(last_line):
                        candidate = page
                else:
                    candidate = None
                pind += 1

            if merge_done:
                # We now need to skip to the next page number
                # The text has been appended to this page, so coalesce the paragraph
                assert merged_page is not None
                assert candidate is not None
                left_margin = merged_page.stats_left_min
                right_margin = merged_page.stats_right
                candidate.texts[-1].coalesce(merged_text, candidate.number, left_margin, right_margin)
                merged_page.texts.remove(merged_text)
                # Put back top/bottom after coalesce if final line
                if save_bottom:
                    # Ignore top as that can confuse things where the 1st para of a page
                    # was merged with a previous.  Keep the original top
                    candidate.texts[-1].bottom = save_bottom
                    if merged_page.is_empty and save_bottom < orphan_space:
                        # This is a short page, so do not merge
                        candidate.page_break_after = True
                        candidate = None

                # Have we removed everything from this page (well, all texts and images)
                if merged_page.is_empty:
                    # Empty page does/may not actually mean blank line
                    # candidate.texts[-1].blank_line_before = 1
                    # If pages are merged, and the merged page gets removed (as here),
                    # and the next page is short (forced page break),
                    # then the merge would fail when this loop restarts.
                    save_candidate = candidate
                    self.pages.remove(merged_page)

    def linearize(self) -> None:
        self.elements: list[Box] = []
        last_region: Region | None = None
        last_block: Box | None = None
        for page in self.pages:
            page_number_inserted = False
            for region in page.regions:
                merge_first_block = last_region is not None and len(last_region.columns) == len(region.columns) and not hasattr(last_block, 'img')
                for i, block in enumerate(region.boxes):
                    if merge_first_block:
                        merge_first_block = False
                        assert last_block is not None
                        if not page_number_inserted:
                            last_block.append(page.number)
                            page_number_inserted = True
                        for elem in block:
                            last_block.append(elem)
                    else:
                        if not page_number_inserted:
                            block.insert(0, page.number)
                            page_number_inserted = True
                        self.elements.append(block)
                    last_block = block
                last_region = region

    def render(self) -> None:
        title = escape(html_title(self.pdf_path))
        # Need to insert font info and styles
        html = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            '<html xmlns="http://www.w3.org/1999/xhtml">',
            '<head>',
            '<title>' + title + '</title>',
            '<meta content="PDF Reflow conversion" name="generator"/>',
            '</head>',
        ]
        body: list[str] = []
        follows_heading = False
        for page in self.pages:
            html_elements = page.to_html(follows_heading)
            body.extend(html_elements)
            # A page without elements leaves the previous heading adjacent to the next page
            if html_elements:
                follows_heading = html_elements[-1].startswith(('<h1', '<h2'))
            if page.page_break_after:
                body += ['<div style="page-break-after:always"></div>']
                follows_heading = False
        # Without this right-to-left text renders with its punctuation in the
        # wrong places, as the reading system assumes left-to-right paragraphs
        raw_body = '\n'.join(body)
        rtl = has_rtl(raw_body) and is_predominantly_rtl(markup_to_text(raw_body))
        html.append('<body dir="rtl">' if rtl else '<body>')
        html += body + ['</body>', '</html>']
        raw = ('\n'.join(html)).replace('</strong><strong>', '')
        raw = raw.replace('</i><i>', '')
        raw = raw.replace('</em><em>', '')
        raw = raw.replace('</b><b>', '')
        raw = raw.replace('</strong> <strong>', ' ')
        raw = raw.replace('</i> <i>', ' ')
        raw = raw.replace('</em> <em>', ' ')
        raw = raw.replace('</b> <b>', ' ')
        with open('index.html', 'wb') as f:
            f.write(raw.encode('utf-8'))
