#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

import errno
import os
import re
import shutil
import subprocess
import unicodedata
from bisect import bisect_left, bisect_right
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple, Protocol, Unpack, cast

from calibre import CurrentDir, prints, xml_replace_entities
from calibre.constants import bundled_binaries_dir, isbsd, iswindows
from calibre.ebooks import ConversionError, DRMError
from calibre.ebooks.chardet import xml_to_unicode
from calibre.ebooks.pdf.bidi import fix_pdftohtml_html, has_rtl
from calibre.ptempfile import PersistentTemporaryFile
from calibre.utils.cleantext import clean_ascii_chars, clean_xml_chars
from calibre.utils.ipc import eintr_retry_call
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from lxml.etree import _Element

    from calibre.type_hints import PopenKwargs


PDFTOHTML = 'pdftohtml' + ('.exe' if iswindows else '')
creationflags = subprocess.DETACHED_PROCESS if iswindows else 0


def popen(cmd: Sequence[str], **kw: Unpack[PopenKwargs]) -> subprocess.Popen[bytes]:
    if iswindows:
        kw['creationflags'] = creationflags
    return subprocess.Popen(cmd, **kw)


if bbd := bundled_binaries_dir():
    PDFTOHTML = os.path.join(bbd, PDFTOHTML)
PDFTOTEXT = os.path.join(os.path.dirname(PDFTOHTML), 'pdftotext' + ('.exe' if iswindows else ''))
PDFINFO = os.path.join(os.path.dirname(PDFTOHTML), 'pdfinfo' + ('.exe' if iswindows else ''))


# Some fonts use the same glyph for an ideograph and for the radical that looks
# like it, and PDFs made with them often have the radical as the text of that
# glyph, so searching the text for the ideograph fails. Of the CJK Radicals
# Supplement block, only the radicals that some font draws with the glyph of the
# ideograph are here, each followed by its ideograph. Which ones are shared
# depends on the font, for example, only Simplified Chinese fonts share the
# glyphs of 角 and 骨. The pairs are from EquivalentUnifiedIdeograph.txt in the
# Unicode Character Database.
CJK_RADICALS_SUPPLEMENT = '''
⺂乛 ⺃乚 ⺅亻 ⺇𠘨 ⺉刂 ⺋㔾 ⺎兀 ⺏尣 ⺐尢 ⺒巳 ⺓幺 ⺔彑 ⺖忄 ⺘扌 ⺙攵
⺛旡 ⺞歺 ⺟母 ⺠民 ⺡氵 ⺢氺 ⺣灬 ⺤爫 ⺦丬 ⺨犭 ⺪𤴔 ⺭礻 ⺮𥫗 ⺯糹 ⺰纟
⺱罓 ⺲罒 ⺳㓁 ⺹耂 ⺺肀 ⺽𦥑 ⺾艹 ⺿艹 ⻁虎 ⻂衤 ⻃覀 ⻄西 ⻅见 ⻆角 ⻇𧢲
⻈讠 ⻉贝 ⻊𧾷 ⻋车 ⻌辶 ⻍辶 ⻎辶 ⻐钅 ⻑長 ⻒镸 ⻓长 ⻔门 ⻕𨸏 ⻖阝 ⻘青
⻙韦 ⻚页 ⻛风 ⻜飞 ⻝食 ⻞𩙿 ⻟飠 ⻠饣 ⻡𩠐 ⻢马 ⻣骨 ⻤鬼 ⻥鱼 ⻦鸟 ⻧卤
⻨麦 ⻩黄 ⻪黾 ⻫斉 ⻬齐 ⻭歯 ⻮齿 ⻯竜 ⻰龙 ⻱龜 ⻲亀 ⻳龟
'''.split()
CJK_RADICAL_TRANSLATION = {ord(radical): ideograph for radical, ideograph in CJK_RADICALS_SUPPLEMENT} | {
    c: unicodedata.normalize('NFKC', chr(c)) for c in range(0x2F00, 0x2FD6)
}
# The glyphs of these two radicals are those of different ideographs in the fonts
# for different languages. The ones in CJK_RADICAL_TRANSLATION are for
# Traditional Chinese and Korean.
JAPANESE_RADICALS = {ord('⼾'): '戸', ord('⿊'): '黒'}
SIMPLIFIED_CHINESE_RADICALS = {ord('⼾'): '户'}
# Common characters that differ between Simplified and Traditional Chinese
SIMPLIFIED_CHINESE_CHARS = '这们为时说对还个长门见车马风'
TRADITIONAL_CHINESE_CHARS = '這們為時說對還個長門見車馬風'


def cjk_radicals_for_language(text: str) -> dict[int, str]:
    """
    The replacements for the radicals that depend on the language of text,
    whose other radicals must already have been replaced
    """
    # Japanese has about as many kana as ideographs, while Chinese text can
    # quote some. The middle dot and the prolonged sound mark of the katakana
    # block are not counted, as they are also used in other languages.
    num_kana = len(re.findall(r'[\u3041-\u3096\u30a1-\u30fa]', text))
    num_ideographs = len(re.findall(r'[\u3400-\u4dbf\u4e00-\u9fff]', text))
    if num_kana and num_kana * 5 >= num_ideographs:
        return JAPANESE_RADICALS
    num_simplified = len(re.findall(f'[{SIMPLIFIED_CHINESE_CHARS}]', text))
    num_traditional = len(re.findall(f'[{TRADITIONAL_CHINESE_CHARS}]', text))
    return SIMPLIFIED_CHINESE_RADICALS if num_simplified > num_traditional else {}


def replace_cjk_radicals(text: str) -> str:
    if re.search(r'[\u2e80-\u2fd5]', text) is None:
        return text
    ans = text.translate(CJK_RADICAL_TRANSLATION)
    if re.search(r'[⼾⿊]', text) is not None and (replacements := cjk_radicals_for_language(ans)):
        ans = text.translate(CJK_RADICAL_TRANSLATION | replacements)
    return ans


# Searchable PDFs made by OCR programs, such as ABBYY FineReader or OCRmyPDF,
# have scanned pages with invisible text over them, which pdftohtml leaves out
# unless it is given -hidden. Giving it -hidden for all pages would duplicate
# the text of pages that have both visible text and an invisible copy of it,
# and leaving it out loses the text of the scanned pages of a PDF that also has
# some visible text, such as a cover page or a watermark on every page. So the
# content streams of the pages are first read with podofo, which is fast, as
# nothing is drawn and no images are decoded, to find the pages whose text is
# invisible. pdftotext, which extracts the text of a page, invisible or not,
# much faster than pdftohtml, gives the text of those pages. Scanned pages
# are covered by images of themselves, whose extraction is by far the
# slowest part of the conversion, so pdftohtml is only run for the other
# pages.
#
# The text of a page is its invisible text if it has at most this many
# characters of visible text, as a watermark or running head can be visible
OCR_PAGE_MAX_VISIBLE_CHARS = 500
# and more than this many times as many characters of invisible text. A page
# with visible text and an invisible copy of it has only as many.
OCR_PAGE_MIN_HIDDEN_TEXT_FACTOR = 3
# Such a page is scanned, and its images are not extracted, if images cover at
# least this fraction of it. Their areas are added up, as a scanned page can
# be split into layers, strips or tiles.
OCR_PAGE_MIN_IMAGE_COVERAGE = 0.5
# Pages whose invisible text is used, and are at most this many pages apart,
# are extracted by one run of pdftotext, to avoid opening the PDF once for
# each of them
OCR_PAGE_MAX_GAP = 10
# The positions and sizes in the XML output of pdftohtml are in points
# multiplied by this
PDFTOHTML_ZOOM = 1.5
# The copy of the PDF without images, and the output of pdftohtml for it, from
# which the styles of the invisible text come, see ocr_text_styles()
OCR_STYLES_PDF, OCR_STYLES_XML = 'ocr-text.pdf', 'ocr-text.xml'


class OCRPages(NamedTuple):
    # The page numbers, from 1, of the pages whose text is their invisible text
    hidden_text: frozenset[int]
    # Those of them that are scanned, see OCR_PAGE_MIN_IMAGE_COVERAGE
    scanned: frozenset[int]
    page_count: int
    # Whether any of the invisible text of those pages is in a font that
    # pdftohtml shows as bold or italic, see ocr_text_styles()
    styled: bool


def find_ocr_pages(pdf_path: str) -> OCRPages | None:
    # See OCR_PAGE_MAX_VISIBLE_CHARS. None if the PDF cannot be read.
    from calibre.utils.podofo import get_page_content_stats

    try:
        stats = get_page_content_stats(pdf_path)
    except Exception as err:
        prints(f'Failed to read the PDF to find pages with invisible text, as made by OCR programs: {err}')
        return None
    hidden_text: set[int] = set()
    scanned: set[int] = set()
    styled = False
    for num, page_stats in enumerate(stats, start=1):
        if page_stats is None:
            continue
        visible, invisible, coverage, styled_invisible = page_stats
        if visible <= OCR_PAGE_MAX_VISIBLE_CHARS and invisible > OCR_PAGE_MIN_HIDDEN_TEXT_FACTOR * visible:
            hidden_text.add(num)
            styled = styled or styled_invisible > 0
            if coverage >= OCR_PAGE_MIN_IMAGE_COVERAGE:
                scanned.add(num)
    return OCRPages(frozenset(hidden_text), frozenset(scanned), len(stats), styled)


def page_ranges(pages: Iterable[int], max_gap: int = 1) -> list[tuple[int, int]]:
    # Ranges of the page numbers in pages, joining those at most max_gap apart
    ans: list[tuple[int, int]] = []
    for num in sorted(pages):
        if ans and num - ans[-1][1] <= max_gap:
            ans[-1] = ans[-1][0], num
        else:
            ans.append((num, num))
    return ans


def local_name(elem: _Element) -> str:
    tag = elem.tag
    return tag.rpartition('}')[2] if isinstance(tag, str) else ''


def pdftotext_pages(pdf_path: str, pages: Iterable[int]) -> dict[int, _Element] | None:
    """
    The <page> elements of the output of pdftotext -bbox-layout for pages, by
    page number, which have the position of every line and word of the text of
    the page, invisible or not. None if pdftotext fails.
    """
    from calibre.utils.xml_parse import safe_xml_fromstring

    ans: dict[int, _Element] = {}
    for first, last in page_ranges(pages, OCR_PAGE_MAX_GAP):
        cmd = [PDFTOTEXT, '-enc', 'UTF-8', '-bbox-layout', '-q', '-f', str(first), '-l', str(last), pdf_path, '-']
        try:
            p = popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.PIPE)
        except OSError as err:
            prints(f'Failed to run pdftotext to extract the invisible text of pages {first} to {last}: {err}')
            return None
        raw, err_output = p.communicate()
        if p.returncode != 0:
            prints(f'pdftotext failed to extract the invisible text of pages {first} to {last} with return code: {p.returncode}')
            prints(err_output.decode('utf-8', 'replace').strip())
            return None
        try:
            root = safe_xml_fromstring(clean_ascii_chars(raw))
        except Exception as err:
            prints(f'Failed to parse the invisible text of pages {first} to {last} from pdftotext: {err}')
            return None
        page_elems = [e for e in root.iter() if local_name(e) == 'page']
        if len(page_elems) != last - first + 1:
            prints(f'pdftotext output {len(page_elems)} pages for pages {first} to {last}')
            return None
        for num, page in enumerate(page_elems, start=first):
            ans[num] = page
    return ans


class RunPdftohtml(Protocol):
    # Runs pdftohtml for the pages, all if None, writing its output to output.
    # With src, it runs for that PDF instead, and extracts no images.
    def __call__(self, output: str, hidden: bool = False, pages: tuple[int, int] | None = None, src: str | None = None) -> None: ...


class FontNumbers:
    # The fonts of the XML output of pdftohtml are numbered from 0 in each
    # run, so those of the outputs that are put together, and of the text from
    # pdftotext, are given the number of the same font, or a new one

    def __init__(self) -> None:
        self.numbers: dict[tuple[tuple[str, str], ...], str] = {}

    def number(self, key: tuple[tuple[str, str], ...], page: _Element) -> str:
        # The number of the font with the attributes in key, adding a
        # <fontspec> for it to page if it is new
        from lxml import etree

        ans = self.numbers.get(key)
        if ans is None:
            ans = self.numbers[key] = str(len(self.numbers))
            spec = etree.Element('fontspec')
            spec.set('id', ans)
            for name, value in key:
                spec.set(name, value)
            page.insert(0, spec)
        return ans


def font_key(spec: _Element) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((str(k), str(v)) for k, v in spec.attrib.items() if k != 'id'))


def coordinate(elem: _Element, name: str) -> float:
    try:
        return float(cast('str', elem.get(name)))
    except TypeError, ValueError:
        return 0


class StyleRun(NamedTuple):
    # A part of a <text> element of the XML output of pdftohtml in one style,
    # in its coordinates, with its width a share of that of the element in
    # proportion to its number of characters
    top: float
    bottom: float
    left: float
    right: float
    italic: bool
    bold: bool


def style_parts(elem: _Element, italic: bool, bold: bool, parts: list[tuple[str, bool, bool]]) -> None:
    # Append the text of elem, a <text> element of pdftohtml or one inside it, to parts as (text, italic, bold)
    italic = italic or elem.tag == 'i'
    bold = bold or elem.tag == 'b'
    if elem.text:
        parts.append((elem.text, italic, bold))
    for child in elem:
        style_parts(child, italic, bold, parts)
        if child.tail:
            parts.append((child.tail, italic, bold))


def style_runs(page: _Element) -> list[StyleRun]:
    # The style runs of the <text> elements of page, in the XML output of pdftohtml
    ans: list[StyleRun] = []
    for text in page.iterchildren('text'):
        top, left = coordinate(text, 'top'), coordinate(text, 'left')
        bottom, width = top + coordinate(text, 'height'), coordinate(text, 'width')
        parts: list[tuple[str, bool, bool]] = []
        style_parts(text, False, False, parts)
        total = sum(len(p[0]) for p in parts) or 1
        for part, italic, bold in parts:
            right = left + width * len(part) / total
            ans.append(StyleRun(top, bottom, left, right, italic, bold))
            left = right
    return ans


class PageStyles:
    # The style runs of a page, sorted by their top, to find the run of a word fast

    def __init__(self, runs: list[StyleRun]) -> None:
        self.runs = sorted(runs, key=lambda r: r.top)
        self.tops = [r.top for r in self.runs]
        self.max_height = max((r.bottom - r.top for r in self.runs), default=0)

    def style_at(self, x: float, y: float) -> tuple[bool, bool]:
        # (italic, bold) of the style run that has the point, in the coordinates of pdftohtml
        for run in self.runs[bisect_left(self.tops, y - self.max_height) : bisect_right(self.tops, y)]:
            if run.top <= y <= run.bottom and run.left <= x <= run.right:
                return run.italic, run.bold
        return False, False


def ocr_text_styles(pdf_path: str, pages: Iterable[int], run: RunPdftohtml) -> dict[int, PageStyles]:
    """
    The style runs of the invisible text of pages, by page number, from
    pdftohtml run on a copy of the PDF whose images are replaced by an image
    of one pixel, as pdftotext gives no style, and pdftohtml decodes every
    image, which for JPEG 2000 images is slow. Empty if that fails. Inline
    images are left as they are, as they are small, and cannot be JPEG 2000.
    The pages of the copy keep their rotation, as both pdftotext and pdftohtml
    give the positions of the text of a rotated page as it is shown.
    """
    from calibre.utils.podofo import blank_images
    from calibre.utils.xml_parse import safe_xml_fromstring

    src, output = OCR_STYLES_PDF, OCR_STYLES_XML
    ans: dict[int, PageStyles] = {}
    try:
        blank_images(pdf_path, src)
        for first, last in page_ranges(pages, OCR_PAGE_MAX_GAP):
            run(output, hidden=True, pages=(first, last), src=src)
            with open(output, 'rb') as f:
                root = safe_xml_fromstring(clean_ascii_chars(f.read()))
            for page in root.iterchildren('page'):
                ans[int(cast('str', page.get('number')))] = PageStyles(style_runs(page))
    except Exception as err:
        prints(f'Failed to find the styles of the invisible text, as made by OCR programs: {err}')
        return {}
    finally:
        for x in (src, output):
            if os.path.exists(x):
                os.remove(x)
    return ans


class Word(NamedTuple):
    # A word of the output of pdftotext, in its coordinates
    left: float
    top: float
    right: float
    bottom: float
    text: str


# The bottoms of the lines of a row of the page differ by at most this many
# times the height of the smaller words, as the parts of a line split by
# pdftotext do not always have the same bottom, but a large initial letter
# next to the second line of a paragraph is not in its row
ROW_TOLERANCE = 0.3
# Two parts of a row are one line if a line of the nearest row above and of
# the nearest row below that have text on both sides of the gap between them
# spans all of it, which is true for the wide spaces of a justified line, as
# pdftotext seldom splits two neighboring lines at the same place, but not for
# a column gutter or the space between the cells of a table, even next to a
# short line of a column or cell, as the gap then reaches the next column, or
# next to text as wide as the page, as a single line of a table or of two
# columns cannot be told apart from a justified line. Rows at most this many
# rows away are looked at.
JOIN_MAX_ROWS_AWAY = 8


def word_height(line: list[Word]) -> float:
    heights = sorted(w.bottom - w.top for w in line)
    return heights[len(heights) // 2]


def is_plain_line(line: list[Word]) -> bool:
    # Rotated or right to left lines keep the words and lines of pdftotext, as
    # a join by position would put their words in the wrong order. A right to
    # left line is known by its letters, as one of a single word is in order.
    return (
        all(a.left <= b.left for a, b in pairwise(line))
        and max(w.bottom for w in line) - min(w.top for w in line) <= 2 * word_height(line)
        and not has_rtl(''.join(w.text for w in line))
    )


def rows_of_lines(lines: list[list[Word]]) -> list[list[list[Word]]]:
    # The lines of pdftotext, each a list of words, put into rows at the same height, sorted from top to bottom, each row sorted from left to right
    def bottom(line: list[Word]) -> float:
        return max(w.bottom for w in line)

    rows: list[list[list[Word]]] = []
    first_bottom = first_height = 0.0
    for line in sorted(lines, key=bottom):
        if rows and bottom(line) - first_bottom <= ROW_TOLERANCE * min(word_height(line), first_height):
            rows[-1].append(line)
        else:
            rows.append([line])
            first_bottom, first_height = bottom(line), word_height(line)
    for row in rows:
        row.sort(key=lambda line: line[0].left)
    return rows


class RowExtent(NamedTuple):
    # The left and right of a row of the page, and the left and right of each of its lines
    left: float
    right: float
    lines: tuple[tuple[float, float], ...]


def join_rows(rows: list[list[list[Word]]]) -> list[list[Word]]:
    # The lines of rows, sorted from top to bottom, joined at the gaps that the
    # text of the rows next to them crosses, see JOIN_MAX_ROWS_AWAY
    extents = [
        RowExtent(row[0][0].left, max(line[-1].right for line in row), tuple((line[0].left, max(w.right for w in line)) for line in row)) for row in rows
    ]

    def nearest_spans(start: float, end: float, others: Iterable[RowExtent]) -> bool | None:
        # Whether a line of the nearest of others with text on both sides of
        # the gap from start to end spans it, None if there is no such row
        for extent in others:
            if extent.left < start and end < extent.right:
                return any(left <= start and end <= right for left, right in extent.lines)
        return None

    def crossed(i: int, start: float, end: float) -> bool:
        above = nearest_spans(start, end, reversed(extents[max(0, i - JOIN_MAX_ROWS_AWAY) : i]))
        below = nearest_spans(start, end, extents[i + 1 : i + 1 + JOIN_MAX_ROWS_AWAY])
        found = [c for c in (above, below) if c is not None]
        return bool(found) and all(found)

    ans: list[list[Word]] = []
    for i, row in enumerate(rows):
        current = list(row[0])
        right = extents[i].lines[0][1]
        for line, (line_left, line_right) in zip(row[1:], extents[i].lines[1:]):
            if line_left <= right or crossed(i, right, line_left):
                current.extend(line)
            else:
                ans.append(current)
                current = list(line)
            right = max(right, line_right)
        ans.append(current)
    return ans


def set_text_from_pdftotext(page: _Element, text_page: _Element, fonts: FontNumbers, styles: PageStyles) -> None:
    """
    Replace the <text> elements of page, in the XML output of pdftohtml, with
    one for each line of text_page, the output of pdftotext for it, with the
    italic and bold of styles, see ocr_text_styles()
    """
    for text in page.xpath('descendant::text'):
        parent = text.getparent()
        if parent is not None:
            parent.remove(text)
    # pdftotext can split a line of the page into lines at large gaps between
    # words, which the reflow would make into paragraphs, so join_rows() puts
    # the parts of a line together again
    plain: list[list[Word]] = []
    other: list[list[Word]] = []
    for line in text_page.iter():
        if local_name(line) != 'line':
            continue
        words = [
            Word(coordinate(w, 'xMin'), coordinate(w, 'yMin'), coordinate(w, 'xMax'), coordinate(w, 'yMax'), word)
            for w in line
            if local_name(w) == 'word' and (word := (w.text or '').strip())
        ]
        if words:
            (plain if is_plain_line(words) else other).append(words)
    for words in join_rows(rows_of_lines(plain)):
        add_ocr_text(page, words, fonts, styles)
    for words in other:
        add_ocr_text(page, words, fonts, styles)


def add_ocr_text(page: _Element, words: list[Word], fonts: FontNumbers, styles: PageStyles) -> None:
    # Add a <text> element for words, a line of pdftotext, to page, with the italic and bold of styles
    from lxml import etree

    z = PDFTOHTML_ZOOM
    # The size of the font is the height of the words, which, unlike that
    # of the line, does not include the space between the lines
    size = max(1, round(word_height(words) * z))
    left = min(w.left for w in words) * z
    text = etree.SubElement(page, 'text')
    text.set('top', str(round(max(w.bottom for w in words) * z - size)))
    text.set('left', str(round(left)))
    text.set('width', str(round(max(w.right for w in words) * z - left)))
    text.set('height', str(size))
    text.set('font', fonts.number((('color', '#000000'), ('family', 'OCRText'), ('size', str(size))), page))
    groups: list[tuple[tuple[bool, bool], list[str]]] = []
    for w in words:
        style = styles.style_at((w.left + w.right) / 2 * z, (w.top + w.bottom) / 2 * z)
        if groups and groups[-1][0] == style:
            groups[-1][1].append(w.text)
        else:
            groups.append((style, [w.text]))
    last: _Element | None = None
    for i, ((italic, bold), group) in enumerate(groups):
        s = ' '.join(group) + (' ' if i < len(groups) - 1 else '')
        if not italic and not bold:
            if last is None:
                text.text = (text.text or '') + s
            else:
                last.tail = (last.tail or '') + s
            continue
        last = etree.SubElement(text, 'b' if bold else 'i')
        inner = etree.SubElement(last, 'i') if italic and bold else last
        inner.text = s


def convert_ocr_pages(pdf_path: str, index: str, ocr_pages: OCRPages, run: RunPdftohtml) -> bool:
    """
    Write the XML output of pdftohtml for the PDF to index, with the
    invisible text of the pages in ocr_pages, extracted by pdftotext, and
    running pdftohtml, with run(), only for the pages that are not scanned.
    False, having written nothing, if pdftotext fails.
    """
    from lxml import etree

    from calibre.utils.xml_parse import safe_xml_fromstring

    text_pages = pdftotext_pages(pdf_path, ocr_pages.hidden_text)
    if text_pages is None:
        return False
    styles = ocr_text_styles(pdf_path, ocr_pages.hidden_text, run) if ocr_pages.styled else {}
    other_pages = [num for num in range(1, ocr_pages.page_count + 1) if num not in ocr_pages.scanned]
    root = etree.Element('pdf2xml')
    pages: dict[int, _Element] = {}
    fonts = FontNumbers()
    outline: _Element | None = None
    ranges: list[tuple[int, int] | None] = [None] if len(other_pages) == ocr_pages.page_count else list(page_ranges(other_pages))
    for pages_range in ranges:
        # Each part has its own name, which its images are named after
        output = index if pages_range is None else f'part{pages_range[0]}.xml'
        run(output, pages=pages_range)
        with open(output, 'rb') as f:
            part = safe_xml_fromstring(clean_ascii_chars(f.read()))
        if output != index:
            os.remove(output)
        part_fonts = {cast('str', spec.get('id')): font_key(spec) for spec in part.iter('fontspec')}
        for page in part.iterchildren('page'):
            for spec in page.xpath('descendant::fontspec'):
                cast('_Element', spec.getparent()).remove(spec)
            for text in page.xpath('descendant::text'):
                if (key := part_fonts.get(cast('str', text.get('font')))) is not None:
                    text.set('font', fonts.number(key, page))
            pages[int(cast('str', page.get('number')))] = page
        if outline is None:
            # Every part has the outline of the whole PDF
            outline = next(part.iterchildren('outline'), None)
    for num in sorted(ocr_pages.scanned):
        # Scanned pages are only their text, see OCR_PAGE_MIN_IMAGE_COVERAGE
        text_page = text_pages[num]
        page = pages[num] = etree.Element('page')
        page.set('number', str(num))
        page.set('position', 'absolute')
        page.set('top', '0')
        page.set('left', '0')
        page.set('height', str(round(coordinate(text_page, 'height') * PDFTOHTML_ZOOM)))
        page.set('width', str(round(coordinate(text_page, 'width') * PDFTOHTML_ZOOM)))
    for num in sorted(ocr_pages.hidden_text):
        if (page := pages.get(num)) is not None:
            set_text_from_pdftotext(page, text_pages[num], fonts, styles.get(num) or PageStyles([]))
    for num in sorted(pages):
        root.append(pages[num])
    if outline is not None:
        root.append(outline)
    prints(
        f'Using the invisible text, as made by OCR programs, of {len(ocr_pages.hidden_text)} pages,'
        f' and not extracting the images of the {len(ocr_pages.scanned)} of them that are scanned'
    )
    with open(index, 'wb') as f:
        f.write(etree.tostring(root.getroottree(), encoding='utf-8', xml_declaration=True))
    return True


class CropArea(NamedTuple):
    # The part of a page that is shown, in the coordinates of the XML output of pdftohtml
    left: int
    top: int
    width: int
    height: int


def crop_areas(pdf_path: str) -> dict[int, CropArea]:
    """
    The visible area of every page whose CropBox is not the same as its
    MediaBox, by page number. pdftohtml and pdftotext give the whole MediaBox.
    Empty if pdfinfo fails.
    """
    # A last page past the end means all pages
    cmd = [PDFINFO, '-enc', 'UTF-8', '-box', '-f', '1', '-l', str(2**31 - 1), pdf_path]
    try:
        p = popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.PIPE)
    except OSError as err:
        prints(f'Failed to run pdfinfo to find the crop boxes of the pages: {err}')
        return {}
    raw, err_output = p.communicate()
    if p.returncode != 0:
        prints(f'pdfinfo failed to find the crop boxes of the pages with return code: {p.returncode}')
        prints(err_output.decode('utf-8', 'replace').strip())
        return {}
    rotations: dict[int, int] = {}
    boxes: dict[str, dict[int, tuple[float, float, float, float]]] = {'MediaBox': {}, 'CropBox': {}}
    for line in raw.decode('utf-8', 'replace').splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0] != 'Page' or not parts[1].isdigit():
            continue
        num, name = int(parts[1]), parts[2].rstrip(':')
        if name == 'rot':
            rotations[num] = int(parts[3])
        elif name in boxes and len(parts) == 7:
            x1, y1, x2, y2 = map(float, parts[3:])
            boxes[name][num] = x1, y1, x2, y2

    ans: dict[int, CropArea] = {}
    for num, crop in boxes['CropBox'].items():
        media = boxes['MediaBox'].get(num)
        if media is None or crop == media:
            continue
        (mx1, my1, mx2, my2), (x1, y1, x2, y2) = media, crop
        width, height = x2 - x1, y2 - y1
        # The distances of the CropBox from the left and top of the page as it is shown, that is, rotated clockwise
        match rotations.get(num, 0):
            case 90:
                left, top, width, height = y1 - my1, x1 - mx1, height, width
            case 180:
                left, top = mx2 - x2, y1 - my1
            case 270:
                left, top, width, height = my2 - y2, mx2 - x2, height, width
            case _:
                left, top = x1 - mx1, my2 - y2
        if width > 0 and height > 0:
            z = PDFTOHTML_ZOOM
            ans[num] = CropArea(round(left * z), round(top * z), round(width * z), round(height * z))
    return ans


def crop_page(page: _Element, area: CropArea) -> None:
    """
    Change page, in the XML output of pdftohtml, to be only the area of it,
    removing the text and images that are outside it
    """
    page.set('width', str(area.width))
    page.set('height', str(area.height))
    for elem in page.xpath('descendant::text | descendant::image'):
        left = coordinate(elem, 'left') - area.left
        top = coordinate(elem, 'top') - area.top
        width, height = coordinate(elem, 'width'), coordinate(elem, 'height')
        right, bottom = left + width, top + height
        if elem.tag == 'text':
            # Text is kept whole, so it is inside if its center is
            inside = 0 <= left + width / 2 <= area.width and 0 <= top + height / 2 <= area.height
        else:
            # The size of a mirrored or rotated image can be negative
            (left, right), (top, bottom) = sorted((left, right)), sorted((top, bottom))
            inside = left < area.width and right > 0 and top < area.height and bottom > 0
            right, bottom = min(right, area.width), min(bottom, area.height)
        if not inside:
            cast('_Element', elem.getparent()).remove(elem)
            continue
        # Text that starts outside the page is dropped by the reflow, so start it at the edge
        left, top = max(0, left), max(0, top)
        for name, value in (('left', left), ('top', top), ('width', right - left), ('height', bottom - top)):
            elem.set(name, str(round(value)))


def crop_pages(pdf_path: str, index: str) -> None:
    """
    Apply the CropBox of each page to the XML output of pdftohtml in index, as
    otherwise the reflow measures the lines against the width of the whole
    sheet, and includes things that are not shown, such as printer marks
    """
    from lxml import etree

    from calibre.utils.xml_parse import safe_xml_fromstring

    areas = crop_areas(pdf_path)
    if not areas:
        return
    with open(index, 'rb') as f:
        root = safe_xml_fromstring(clean_ascii_chars(f.read()))
    for page in root.iterchildren('page'):
        if (area := areas.get(int(cast('str', page.get('number'))))) is not None:
            crop_page(page, area)
    with open(index, 'wb') as f:
        f.write(etree.tostring(root.getroottree(), encoding='utf-8', xml_declaration=True))


def pdftohtml(output_dir: str, pdf_path: str, no_images: bool, as_xml: bool = False) -> None:
    """
    Convert the pdf into html using the pdftohtml app.
    This will write the html as index.html into output_dir.
    It will also write all extracted images to the output_dir
    """

    pdfsrc = os.path.join(output_dir, 'src.pdf')
    index = os.path.join(output_dir, 'index.' + ('xml' if as_xml else 'html'))

    with open(pdf_path, 'rb') as src, open(pdfsrc, 'wb') as dest:
        shutil.copyfileobj(src, dest)

    with CurrentDir(output_dir):

        def a(x: str) -> str:
            return os.path.basename(x)

        def run(output: str, hidden: bool = False, pages: tuple[int, int] | None = None, src: str | None = None) -> None:
            cmd = [PDFTOHTML, '-enc', 'UTF-8', '-noframes', '-p', '-nomerge', '-nodrm', src or a(pdfsrc), output]
            if isbsd:
                cmd.remove('-nodrm')
            if no_images or src:
                cmd.append('-i')
            if as_xml:
                cmd.append('-xml')
            if hidden:
                cmd.append('-hidden')
            if pages is not None:
                cmd += ['-f', str(pages[0]), '-l', str(pages[1])]

            logf = PersistentTemporaryFile('pdftohtml_log')
            try:
                # With src, the output is only a list of the pages, so only the errors go into the log
                p = popen(cmd, stderr=logf._fd, stdout=subprocess.DEVNULL if src else logf._fd, stdin=subprocess.PIPE)
            except OSError as err:
                if err.errno == errno.ENOENT:
                    raise ConversionError(_('Could not find pdftohtml, check it is in your PATH'))
                else:
                    raise
            ret = eintr_retry_call(p.wait)
            logf.flush()
            logf.close()
            with open(logf.name, 'rb') as f:
                out = f.read().decode('utf-8', 'replace').strip()
            if ret != 0:
                raise ConversionError(f'pdftohtml failed with return code: {ret}\n{out}')
            if out:
                prints('pdftohtml log:')
                prints(out)
            if not os.path.exists(output) or os.stat(output).st_size < 100:
                raise DRMError()

        # See OCR_PAGE_MAX_VISIBLE_CHARS
        ocr_pages = find_ocr_pages(a(pdfsrc))
        if ocr_pages is None or not ocr_pages.hidden_text:
            run(a(index))
        elif not as_xml or not convert_ocr_pages(a(pdfsrc), a(index), ocr_pages, run):
            # The HTML output cannot be put together from parts, so its text
            # is the invisible text if that of most pages is
            hidden = len(ocr_pages.hidden_text) * 2 > ocr_pages.page_count
            if hidden:
                prints('Using the invisible text, as made by OCR programs, as that of most pages is invisible')
            run(a(index), hidden)

        if as_xml:
            crop_pages(a(pdfsrc), a(index))
            with open(index, 'rb') as f:
                text = f.read().decode('utf-8', 'replace')
            # The outline, which is after the pages, has the titles from the PDF
            # rather than the text of glyphs, and resolve_outline_pages() needs
            # them unchanged
            pages, sep, outline_xml = text.partition('<outline>')
            fixed = replace_cjk_radicals(pages) + sep + outline_xml
            if fixed != text:
                with open(index, 'wb') as f:
                    f.write(fixed.encode('utf-8'))
        else:
            with open(index, 'r+b') as i:
                raw = i.read().decode('utf-8', 'replace')
                raw = replace_cjk_radicals(raw)
                raw = flip_images(raw)
                raw = raw.replace('<head', "<!-- created by calibre's pdftohtml -->\n  <head", 1)
                i.seek(0)
                i.truncate()
                # versions of pdftohtml >= 0.20 output self closing <br> tags, this
                # breaks the pdf heuristics regexps, so replace them
                raw = raw.replace('<br/>', '<br>')
                raw = re.sub(r'<a\s+name=(\d+)', r'<a id="\1"', raw, flags=re.IGNORECASE)
                raw = re.sub(r'<a id="(\d+)"', r'<a id="p\1"', raw, flags=re.IGNORECASE)
                raw = re.sub(r'<a href="index.html#(\d+)"', r'<a href="#p\1"', raw, flags=re.IGNORECASE)
                raw = xml_replace_entities(raw)
                raw = re.sub(r'[\u00a0\u2029]', ' ', raw)
                # pdftohtml outputs the text of a line in visual order, which
                # means right-to-left text comes out with its letters backwards
                raw = fix_pdftohtml_html(raw)

                i.write(raw.encode('utf-8'))

            outline = read_outline(a(pdfsrc))
            if outline is not None:
                write_outline_as_ncx(outline, output_dir)

        try:
            os.remove(pdfsrc)
        except Exception:
            pass


def resolve_outline_pages(outline: _Element, pdf_path: str, report: Callable[[str], object]) -> None:
    """
    Set the page attribute on <item> elements in the pdftohtml generated
    outline that poppler could not resolve, for example, because the PDF
    outline uses JavaScript actions of the form "this.pageNum = N;"
    rather than destinations.
    """
    items = list(outline.iter('item'))
    if all(item.get('page') for item in items):
        return
    from calibre.utils.podofo import get_outline_and_page_count

    try:
        nodes, num_pages = get_outline_and_page_count(pdf_path)
    except Exception as err:
        report(f'Failed to read the PDF outline to resolve Table of Contents destinations: {err}')
        return
    flat: list[dict[str, object]] = []

    def flatten(children: list[dict[str, object]]) -> None:
        for node in children:
            flat.append(node)
            flatten(cast('list[dict[str, object]]', node['children']))

    flatten(nodes)
    if len(flat) != len(items):
        report(f'PDF outline has {len(flat)} entries but pdftohtml found {len(items)}, cannot resolve Table of Contents destinations')
        return

    def normalized(x: object) -> str:
        return ' '.join(str(x or '').split())

    for item, node in zip(items, flat):
        if normalized(item.text) != normalized(node.get('title')):
            report(f'PDF outline entry {node.get("title")!r} does not match pdftohtml entry {item.text!r}, cannot resolve Table of Contents destinations')
            return
    for item, node in zip(items, flat):
        if item.get('page'):
            continue
        page = 0
        if isinstance(dest := node.get('dest'), dict):
            page = int(cast('dict[str, int]', dest)['page'])
        elif isinstance(js := node.get('js'), str) and (m := re.fullmatch(r'\s*this\.pageNum\s*=\s*(\d+)\s*;?\s*', js)):
            page = int(m.group(1)) + 1  # pageNum is zero based
        if 0 < page <= num_pages:
            item.set('page', str(page))
        elif page > num_pages:
            report(f'PDF outline entry {item.text!r} links to page {page} but the PDF has only {num_pages} pages, ignoring it')


def read_outline(pdf_path: str) -> _Element | None:
    """
    Return the outline (bookmarks) of the PDF, as output by pdftohtml, with
    the page attribute of its items set where possible, or None if it has no
    outline. As there is no safe way to pass non-ASCII paths to pdftohtml,
    pdf_path should be relative to the current directory and ASCII only.
    """
    cmd = [PDFTOHTML, '-f', '1', '-l', '1', '-xml', '-i', '-enc', 'UTF-8', '-noframes', '-p', '-nomerge', '-nodrm', '-q', '-stdout', pdf_path]
    if isbsd:
        cmd.remove('-nodrm')
    p = popen(cmd, stdout=subprocess.PIPE)
    assert p.stdout is not None  # stdout=PIPE
    raw = p.stdout.read().strip()
    if p.wait() != 0 or not raw:
        return None
    from calibre.utils.xml_parse import safe_xml_fromstring

    text = clean_xml_chars(xml_to_unicode(raw, strip_encoding_pats=True, assume_utf8=True)[0])
    outline = safe_xml_fromstring(text).xpath('(//outline)[1]')
    if not outline:
        return None
    resolve_outline_pages(outline[0], pdf_path, prints)
    return outline[0]


def write_outline_as_ncx(outline: _Element, output_dir: str) -> None:
    from lxml import etree

    from calibre.ebooks.oeb.polish.toc import TOC, create_ncx

    toc = TOC()
    count = [0]

    def process_node(node: _Element, toc: TOC) -> None:
        for child in node.iterchildren('*'):
            if child.tag == 'outline':
                parent = toc.children[-1] if toc.children else toc
                process_node(child, parent)
            elif child.text:
                page = child.get('page', '1')
                toc.add(child.text, 'index.html', 'p' + page)
                count[0] += 1

    process_node(outline, toc)
    if count[0] > 2:
        root = create_ncx(toc, (lambda x: x), 'pdftohtml', 'en', 'pdftohtml')
        with open(os.path.join(output_dir, 'toc.ncx'), 'wb') as f:
            f.write(etree.tostring(root, pretty_print=True, with_tail=False, encoding='utf-8', xml_declaration=True))


def flip_image(img_path: str, flip: str) -> None:
    from calibre.utils.img import flip_image, image_and_format_from_data, image_to_data

    with open(img_path, 'r+b') as f:
        img, fmt = image_and_format_from_data(f.read())
        img = flip_image(img, horizontal='x' in flip, vertical='y' in flip)
        f.seek(0), f.truncate()
        f.write(image_to_data(img, fmt=fmt))


def flip_images(raw: str) -> str:
    for match in re.finditer(r'<IMG[^>]+/?>', raw, flags=re.IGNORECASE):
        img = match.group()
        m = re.search(r'class="(x|y|xy)flip"', img)
        if m is None:
            continue
        flip = m.group(1)
        src = re.search(r'src="([^"]+)"', img)
        if src is None:
            continue
        img = src.group(1)
        if not os.path.exists(img):
            continue
        flip_image(img, flip)
    raw = re.sub(r'<STYLE.+?</STYLE>\s*', '', raw, flags=re.IGNORECASE | re.DOTALL)

    counter = 0

    def add_alt(m: re.Match[str]) -> str:
        nonlocal counter
        counter += 1
        return m.group(1).rstrip('/') + f' alt="Image {counter}"/>'

    raw = re.sub(r'(<IMG[^>]+)/?>', add_alt, raw, flags=re.IGNORECASE)
    return raw
