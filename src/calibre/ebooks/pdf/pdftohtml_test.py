#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Tests for extracting the invisible text of the scanned pages of searchable
PDFs made by OCR programs, see OCR_PAGE_MAX_VISIBLE_CHARS
"""

import os
import re
import shutil
import unittest
from typing import TYPE_CHECKING, Unpack
from unittest.mock import patch

from calibre.ebooks.pdf import pdftohtml as mod
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.podofo import blank_images, get_page_content_stats
from calibre.utils.xml_parse import safe_xml_fromstring

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Sequence

    from calibre.type_hints import PopenKwargs

# Draws an image covering the whole page, as of a scanned page
FULL_PAGE_IMAGE = 'q 612 0 0 792 0 0 cm /Im1 Do Q\n'
# The footer that some libraries add to every page of the PDFs they provide
WATERMARK = 'BT 0 Tr /F1 8 Tf 60 20 Td (Downloaded from example.org) Tj ET\n'
COVER = 'BT 0 Tr /F1 30 Tf 100 600 Td (Visible Cover Title) Tj ET\n'


def lines(count: int, word: str, invisible: bool) -> str:
    # Lines of text, drawn with text render mode 3, which is invisible, as OCR
    # programs draw their text, if invisible
    mode = 3 if invisible else 0
    return ''.join(f'BT {mode} Tr /F1 11 Tf 60 {740 - i * 16} Td (Line {i} of the {word} text of this page.) Tj ET\n' for i in range(count))


SCANNED = FULL_PAGE_IMAGE + lines(30, 'scanned', True)
ITALIC = 'BT 3 Tr /F2 11 Tf 60 700 Td (These words are in italics.) Tj ET\n'
BODY = lines(30, 'body', False)


def make_pdf(
    path: str,
    pages: Sequence[str],
    outline_page: int = 0,
    rotate: int = 0,
    crop_box: str = '',
    to_unicode: dict[str, str] | None = None,
    outline_title: str = 'The Chapter',
) -> None:
    """
    Write a PDF whose pages are drawn by the content streams in pages, which
    can use the font F1, its italic F2, the 2x2 image Im1, and the form Fm1,
    which draws Im1 over the left half of the unit square. With an entry in
    its outline for outline_page, if not 0, and every page rotated by rotate
    and with the CropBox crop_box, if not empty. With to_unicode, font F1 has
    a ToUnicode CMap that maps each ASCII character code to the given character.
    The entry in the outline has the title outline_title.
    """
    first_page = 9
    cmap_num = first_page + 2 * len(pages)
    font = b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica'
    if to_unicode:
        font += b' /ToUnicode %d 0 R' % cmap_num
    font += b' >>'
    crop = f' /CropBox [{crop_box}]'.encode('ascii') if crop_box else b''
    objs: dict[int, bytes] = {
        1: b'<< /Type /Catalog /Pages 2 0 R /Outlines 6 0 R >>' if outline_page else b'<< /Type /Catalog /Pages 2 0 R >>',
        2: b'<< /Type /Pages /Kids [%s] /Count %d >>' % (b' '.join(b'%d 0 R' % (first_page + 2 * i + 1) for i in range(len(pages))), len(pages)),
        3: font,
        4: b'<< /Type /XObject /Subtype /Image /Width 2 /Height 2 /ColorSpace /DeviceGray /BitsPerComponent 8 /Length 4 >>\n'
        b'stream\n\x80\x90\xa0\xb0\nendstream',
        5: b'<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Matrix [0.5 0 0 1 0 0]'
        b' /Resources << /XObject << /Im1 4 0 R >> >> /Length 7 >>\n'
        b'stream\n/Im1 Do\nendstream',
        6: b'<< /Type /Outlines /First 7 0 R /Last 7 0 R /Count 1 >>',
        7: b'<< /Title <feff%s> /Parent 6 0 R /Dest [%d 0 R /XYZ 0 792 0] >>'
        % (outline_title.encode('utf-16-be').hex().encode('ascii'), first_page + 2 * max(0, outline_page - 1) + 1),
        8: b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique >>',
    }
    for i, content in enumerate(pages):
        c = content.encode('ascii')
        objs[first_page + 2 * i] = b'<< /Length %d >>\nstream\n%s\nendstream' % (len(c), c)
        objs[first_page + 2 * i + 1] = (
            b'<< /Type /Page /Parent 2 0 R /Rotate %d /MediaBox [0 0 612 792]%s /Resources'
            b' << /Font << /F1 3 0 R /F2 8 0 R >> /XObject << /Im1 4 0 R /Fm1 5 0 R >> >>'
            b' /Contents %d 0 R >>' % (rotate, crop, first_page + 2 * i)
        )
    if to_unicode:
        cmap = [
            '/CIDInit /ProcSet findresource begin',
            '12 dict begin',
            'begincmap',
            '/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def',
            '/CMapName /Adobe-Identity-UCS def',
            '/CMapType 2 def',
            '1 begincodespacerange',
            '<00> <ff>',
            'endcodespacerange',
            f'{len(to_unicode)} beginbfchar',
            *(f'<{ord(code):02X}> <{ch.encode("utf-16-be").hex().upper()}>' for code, ch in to_unicode.items()),
            'endbfchar',
            'endcmap',
            'CMapName currentdict /CMap defineresource pop',
            'end',
            'end',
        ]
        data = '\n'.join(cmap).encode('ascii')
        objs[cmap_num] = b'<< /Length %d >>\nstream\n%s\nendstream' % (len(data), data)
    out = b'%PDF-1.4\n'
    offsets: dict[int, int] = {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += b'%d 0 obj\n%s\nendobj\n' % (num, objs[num])
    xref = len(out)
    size = max(objs) + 1
    out += b'xref\n0 %d\n0000000000 65535 f \n' % size
    out += b''.join(b'%010d 00000 n \n' % offsets[n] for n in range(1, size))
    out += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (size, xref)
    with open(path, 'wb') as f:
        f.write(out)


class TestPageContentStats(unittest.TestCase):
    def stats(self, *pages: str) -> list[tuple[int, int, float, int] | None]:
        with TemporaryDirectory() as tdir:
            path = os.path.join(tdir, 'test.pdf')
            make_pdf(path, pages)
            return get_page_content_stats(path)

    def test_visible_and_invisible_text(self) -> None:
        self.assertEqual(self.stats('BT /F1 12 Tf (abc) Tj ET BT 3 Tr [(de) -200 (f)] TJ ET')[0], (3, 3, 0, 0))

    def test_invisible_text_in_an_italic_font_is_counted(self) -> None:
        page = 'q BT 3 Tr /F1 12 Tf (abc) Tj /F2 12 Tf (de) Tj ET Q BT /F2 12 Tf (fghi) Tj ET'
        self.assertEqual(self.stats(page)[0], (4, 5, 0, 2))

    def test_render_mode_lasts_beyond_text_objects_until_restored(self) -> None:
        # The text rendering mode is part of the graphics state, not of the text object
        page = 'q BT 3 Tr /F1 12 Tf (ab) Tj ET BT (cd) Tj ET Q BT /F1 12 Tf (efg) Tj ET'
        self.assertEqual(self.stats(page)[0], (3, 4, 0, 0))

    def test_image_coverage(self) -> None:
        stats = self.stats(FULL_PAGE_IMAGE, 'q 306 0 0 792 0 0 cm /Im1 Do Q', FULL_PAGE_IMAGE * 2, '')
        self.assertEqual([round(s[2], 3) if s else None for s in stats], [1, 0.5, 2, 0])

    def test_image_in_form_is_transformed_by_the_matrix_of_the_form(self) -> None:
        stats = self.stats('q 612 0 0 792 0 0 cm /Fm1 Do Q')
        self.assertEqual(round((stats[0] or (0, 0, 0))[2], 3), 0.5)

    def test_blank_images_keeps_the_text_and_the_image_coverage(self) -> None:
        with TemporaryDirectory() as tdir:
            path, dest = os.path.join(tdir, 'test.pdf'), os.path.join(tdir, 'blank.pdf')
            make_pdf(path, [SCANNED, SCANNED])
            self.assertEqual(blank_images(path, dest), 1)
            self.assertEqual(get_page_content_stats(dest), get_page_content_stats(path))
            with open(dest, 'rb') as f:
                raw = f.read()
        self.assertIn(b'/Width 1', raw)
        self.assertNotIn(b'\x80\x90\xa0\xb0', raw)


@unittest.skipUnless(shutil.which(mod.PDFTOHTML) and shutil.which(mod.PDFTOTEXT), 'pdftohtml or pdftotext is not available')
class TestInvisibleText(unittest.TestCase):
    def convert(self, pages: Sequence[str], as_xml: bool = True, outline_page: int = 0, rotate: int = 0) -> tuple[list[str], list[str], list[list[str]], str]:
        """
        Convert a PDF with pages drawn by the PDF content in pages, returning
        the output for each page, the names of the images extracted, the
        commands run, and the whole output
        """
        commands: list[list[str]] = []
        original_popen = mod.popen

        def spy(cmd: Sequence[str], **kw: Unpack[PopenKwargs]) -> subprocess.Popen[bytes]:
            commands.append([os.path.basename(cmd[0]).partition('.')[0], *cmd[1:]])
            return original_popen(cmd, **kw)

        with TemporaryDirectory() as tdir, patch.object(mod, 'popen', spy), patch.object(mod, 'prints'):
            src = os.path.join(tdir, 'test.pdf')
            make_pdf(src, pages, outline_page, rotate)
            out = os.path.join(tdir, 'out')
            os.mkdir(out)
            mod.pdftohtml(out, src, False, as_xml=as_xml)
            index = 'index.' + ('xml' if as_xml else 'html')
            with open(os.path.join(out, index), encoding='utf-8') as f:
                raw = f.read()
            images = sorted(x for x in os.listdir(out) if x != index)
        if as_xml:
            return re.findall(r'<page [^>]*/>|<page .*?</page>', raw, flags=re.DOTALL), images, commands, raw
        return re.split(r'<a id="p\d+"></a>', raw)[1:], images, commands, raw

    def page_ranges_run(self, commands: list[list[str]]) -> list[str]:
        # The pages that pdftohtml was run for, other than to read the outline
        ans = []
        for cmd in commands:
            if cmd[0] == 'pdftohtml' and '-stdout' not in cmd and mod.OCR_STYLES_PDF not in cmd:
                ans.append(f'{cmd[cmd.index("-f") + 1]}-{cmd[cmd.index("-l") + 1]}' if '-f' in cmd else 'all')
        return ans

    def test_scanned_pages_of_a_pdf_with_a_visible_cover_get_their_text(self) -> None:
        pages, images, commands, raw = self.convert([COVER, SCANNED, SCANNED, FULL_PAGE_IMAGE + BODY], outline_page=3)
        self.assertEqual(len(pages), 4)
        self.assertIn('Visible Cover Title', pages[0])
        for page in pages[1:3]:
            self.assertEqual(page.count('scanned text'), 30)
        self.assertEqual(pages[3].count('body text'), 30)
        # pdftohtml is run only for the pages that are not scanned, so the
        # images of the scanned pages are not extracted
        self.assertEqual(self.page_ranges_run(commands), ['1-1', '4-4'])
        self.assertTrue(images)
        self.assertFalse([x for x in images if re.search(r'-[23]_\d+\.', x)])
        # The outline is kept once
        self.assertIn('<item page="3">The Chapter</item>', raw)
        self.assertEqual(raw.count('<outline>'), 1)
        # Every font is defined once
        ids = re.findall(r'<fontspec id="(\d+)"', raw)
        self.assertEqual(sorted(ids), sorted(set(ids)))
        for font in re.findall(r'<text [^>]*font="(\d+)"', raw):
            self.assertIn(font, ids)

    def test_visible_watermark_does_not_hide_the_text_of_scanned_pages(self) -> None:
        pages, images, commands, raw = self.convert([SCANNED + WATERMARK] * 3)
        for page in pages:
            self.assertEqual(page.count('scanned text'), 30)
            self.assertEqual(page.count('Downloaded from'), 1)
        self.assertEqual(self.page_ranges_run(commands), [])
        self.assertEqual(images, [])

    def test_invisible_copy_of_visible_text_is_not_duplicated(self) -> None:
        pages, images, commands, raw = self.convert([FULL_PAGE_IMAGE + lines(8, 'visible', False) + lines(8, 'visible', True)] * 2)
        for page in pages:
            self.assertEqual(page.count('visible text'), 8)
        self.assertEqual(self.page_ranges_run(commands), ['all'])

    def test_pdf_with_visible_text_is_converted_as_before(self) -> None:
        pages, images, commands, raw = self.convert([BODY, 'BT /F1 30 Tf 100 600 Td (Chapter One) Tj ET\n', '', BODY])
        self.assertEqual([c[0] for c in commands if '-stdout' not in c], ['pdftohtml', 'pdfinfo'])
        self.assertEqual(self.page_ranges_run(commands), ['all'])
        self.assertEqual(pages[0].count('body text'), 30)

    def test_images_of_page_with_invisible_text_that_is_not_scanned_are_extracted(self) -> None:
        pages, images, commands, raw = self.convert(['q 200 0 0 200 0 0 cm /Im1 Do Q\n' + lines(30, 'scanned', True)])
        self.assertEqual(self.page_ranges_run(commands), ['all'])
        self.assertTrue(images)
        self.assertEqual(pages[0].count('scanned text'), 30)

    def test_html_engine_uses_invisible_text_when_most_pages_are_scanned(self) -> None:
        pages, images, commands, raw = self.convert([COVER, SCANNED, SCANNED], as_xml=False)
        self.assertEqual(sum(page.count('scanned text') for page in pages), 60)
        self.assertIn('Visible Cover Title', pages[0])
        pages, images, commands, raw = self.convert([BODY, BODY, BODY, SCANNED], as_xml=False)
        self.assertEqual(sum(page.count('scanned text') for page in pages), 0)

    def test_failure_of_pdftotext_uses_invisible_text_of_all_pages(self) -> None:
        with patch.object(mod, 'PDFTOTEXT', mod.PDFTOTEXT + '-does-not-exist'):
            pages, images, commands, raw = self.convert([COVER, SCANNED, SCANNED])
        self.assertEqual(self.page_ranges_run(commands), ['all'])
        self.assertIn('Visible Cover Title', pages[0])
        self.assertEqual(sum(page.count('scanned text') for page in pages), 60)

    def test_styles_come_from_a_copy_without_images(self) -> None:
        pages, images, commands, raw = self.convert([COVER, SCANNED, SCANNED + ITALIC, SCANNED])
        styles = [c for c in commands if mod.OCR_STYLES_PDF in c]
        self.assertEqual(len(styles), 1)
        self.assertIn('-hidden', styles[0])
        self.assertIn('-i', styles[0])
        self.assertEqual(styles[0][styles[0].index('-f') + 1 :][:3], ['2', '-l', '4'])

    def test_no_style_pass_without_bold_or_italic_invisible_text(self) -> None:
        pages, images, commands, raw = self.convert([COVER, SCANNED, SCANNED])
        self.assertFalse([c for c in commands if mod.OCR_STYLES_PDF in c])

    def test_italic_of_invisible_text_is_kept(self) -> None:
        pages, images, commands, raw = self.convert([FULL_PAGE_IMAGE + lines(20, 'scanned', True) + ITALIC])
        self.assertIn('<i>These words are in italics.</i>', pages[0])
        self.assertNotIn('<i>Line', pages[0])

    def test_italic_of_invisible_text_of_a_rotated_page_is_kept(self) -> None:
        # The text of a scanned page that is rotated is drawn rotated the other
        # way, to be upright as shown, which is where pdftotext and pdftohtml put it
        text = ''.join(f'BT 3 Tr /F1 11 Tf 0 1 -1 0 {300 + 16 * i} 100 Tm (Line {i} of the scanned text.) Tj ET\n' for i in range(10))
        italic = 'BT 3 Tr /F2 11 Tf 0 1 -1 0 500 100 Tm (These words are in italics.) Tj ET\n'
        pages, images, commands, raw = self.convert([FULL_PAGE_IMAGE + text + italic], rotate=90)
        self.assertIn('<i>These words are in italics.</i>', pages[0])
        self.assertNotIn('<i>Line', pages[0])

    def test_parts_of_a_line_far_apart_are_one_text(self) -> None:
        # pdftotext splits a line at a large gap between its words, as in some justified OCR text
        # The bottoms of the two parts differ a little, as they do in OCR text
        split = 'BT 3 Tr /F1 11 Tf 60 400 Td (The start of a line) Tj ET BT 3 Tr /F1 11 Tf 330 399.5 Td (and its end.) Tj ET\n'
        wide = ''.join(
            f'BT 3 Tr /F1 11 Tf 60 {740 - i * 16} Td (Line {i} of the scanned text of this page, which is as wide as the page.) Tj ET\n' for i in range(20)
        )
        pages, images, commands, raw = self.convert([FULL_PAGE_IMAGE + wide + split])
        texts = re.findall(r'<text [^>]*>(.*?)</text>', pages[0])
        self.assertIn('The start of a line and its end.', texts)

    def ocr_texts(self, lines: Sequence[Sequence[tuple[float, float, str]]], height: float = 10) -> list[str]:
        # The texts made from the lines of pdftotext, each of words as (left, bottom, text), with the width of five points a letter
        from lxml import etree

        text_page = etree.Element('page')
        for words in lines:
            line = etree.SubElement(text_page, 'line')
            for left, bottom, word in words:
                etree.SubElement(line, 'word', xMin=str(left), yMin=str(bottom - height), xMax=str(left + 5 * len(word)), yMax=str(bottom)).text = word
        page = etree.Element('page', number='1')
        mod.set_text_from_pdftotext(page, text_page, mod.FontNumbers(), mod.PageStyles([]))
        self.texts = list(page.iter('text'))
        return [''.join(t.itertext()) for t in self.texts]

    def test_right_to_left_line_keeps_the_order_of_pdftotext(self) -> None:
        # A join or a sort by position would reverse the words of a right to left line
        self.assertEqual(self.ocr_texts([[(300, 60, 'first'), (200, 60, 'second'), (100, 60, 'third')]]), ['first second third'])
        self.assertEqual((self.texts[0].get('left'), self.texts[0].get('width')), ('150', '338'))
        # Even when pdftotext splits it into parts of a single word, known by its letters
        wide = [[(100, 60 + 14 * i, 'x' * 50)] for i in range(1, 4)]
        self.assertIn('\u05d0\u05d1', self.ocr_texts([[(300, 60, '\u05d0\u05d1')], [(100, 60, '\u05d2\u05d3')], *wide]))

    def body_rows(self, count: int, top: float, label: str) -> list[list[tuple[float, float, str]]]:
        # Lines as wide as the page, each of four words, the first count rows of a page from top
        return [[(60 + 120 * j, top + 14 * i, f'{label}{i}w{j}' + 'x' * 10) for j in range(4)] for i in range(count)]

    def test_lines_of_two_columns_next_to_wide_text_are_not_joined(self) -> None:
        # The wide text crosses the gutter, but the nearest row of the columns does not
        columns = [[(60 + 260 * c, 400 + 14 * i, f'c{c}r{i}' + 'x' * 30)] for i in range(4) for c in range(2)]
        texts = self.ocr_texts(self.body_rows(20, 100, 'body') + columns + self.body_rows(10, 470, 'end'))
        for i in range(4):
            self.assertIn(f'c0r{i}' + 'x' * 30, texts)
            self.assertIn(f'c1r{i}' + 'x' * 30, texts)

    def test_short_line_of_a_column_or_cell_is_not_joined(self) -> None:
        # The gap after a short line reaches the next column, which the lines next to it do not span
        rows = [[(60, 100 + 14 * i, 'short' if i == 3 else 'x' * 40)] for i in range(8)]
        cells = [[(320, 100 + 14 * i, f'{i}.00' + 'y' * 30)] for i in range(8)]
        texts = self.ocr_texts(rows + cells)
        self.assertIn('short', texts)
        self.assertIn('3.00' + 'y' * 30, texts)

    def test_split_line_among_wide_text_is_joined(self) -> None:
        split = [[(60, 380, 'start'), (100, 380, 'more')], [(400, 380, 'end')]]
        texts = self.ocr_texts(self.body_rows(20, 100, 'body') + split + self.body_rows(5, 394, 'end'))
        self.assertIn('start more end', texts)

    def test_lines_of_two_columns_are_not_joined(self) -> None:
        # The text of other rows does not cross the gutter between two columns, but it crosses the wide spaces of a justified line
        columns = ''.join(
            f'BT 3 Tr /F1 11 Tf 60 {740 - i * 16} Td (Left column, line {i}.) Tj ET BT 3 Tr /F1 11 Tf 320 {740 - i * 16} Td (Right column, line {i}.) Tj ET\n'
            for i in range(20)
        )
        pages, images, commands, raw = self.convert([FULL_PAGE_IMAGE + columns])
        texts = re.findall(r'<text [^>]*>(.*?)</text>', pages[0])
        self.assertIn('Left column, line 3.', texts)
        self.assertIn('Right column, line 3.', texts)

    def test_page_ranges(self) -> None:
        self.assertEqual(mod.page_ranges([5, 1, 2, 3]), [(1, 3), (5, 5)])
        self.assertEqual(mod.page_ranges([1, 11, 22], max_gap=10), [(1, 11), (22, 22)])
        self.assertEqual(mod.page_ranges([]), [])


@unittest.skipUnless(shutil.which(mod.PDFTOHTML) and shutil.which(mod.PDFINFO), 'pdftohtml or pdfinfo is not available')
class TestCropBox(unittest.TestCase):
    def test_pages_are_cropped_to_their_crop_box(self) -> None:
        def text(x: int, y: int, s: str) -> str:
            return f'BT /F1 10 Tf {x} {y} Td ({s}) Tj ET\n'

        # The visible area is 300 x 500 points, at a different distance from each edge of the sheet
        content = text(150, 400, 'inside') + text(10, 400, 'left') + text(150, 750, 'above')
        # A mirrored image of the whole sheet, and one outside the visible area
        content += 'q -612 0 0 -792 612 792 cm /Im1 Do Q\n'
        content += 'q 50 0 0 50 500 20 cm /Im1 Do Q\n'
        # The position of the baseline of the visible text in the area as shown, for each rotation
        expected = {0: (50, 300), 90: (200, 50), 180: (250, 200), 270: (300, 250)}
        for rotate, (x, y) in expected.items():
            with self.subTest(rotate=rotate), TemporaryDirectory() as tdir:
                src = os.path.join(tdir, 'test.pdf')
                make_pdf(src, [content], rotate=rotate, crop_box='100 200 400 700')
                mod.pdftohtml(tdir, src, False, as_xml=True)
                with open(os.path.join(tdir, 'index.xml'), 'rb') as f:
                    page = safe_xml_fromstring(f.read()).find('page')
                assert page is not None
                width, height = (500, 300) if rotate % 180 else (300, 500)
                z = mod.PDFTOHTML_ZOOM
                self.assertEqual((float(page.get('width', 0)), float(page.get('height', 0))), (width * z, height * z))
                texts = page.findall('text')
                self.assertEqual([''.join(t.itertext()) for t in texts], ['inside'])
                # The text is near its baseline, whichever way it runs from there
                t = texts[0]
                left, top = mod.coordinate(t, 'left'), mod.coordinate(t, 'top')
                # pdftohtml gives a negative width to upside down text
                left, right = sorted((left, left + mod.coordinate(t, 'width')))
                bottom = top + mod.coordinate(t, 'height')
                slack = 15 * z
                self.assertTrue(left - slack <= x * z <= right + slack and top - slack <= y * z <= bottom + slack, (left, top, right, bottom))
                # Only the image of the whole sheet is kept, limited to the visible area
                images = page.findall('image')
                self.assertEqual(len(images), 1)
                for got, wanted in zip((mod.coordinate(images[0], n) for n in ('left', 'top', 'width', 'height')), (0, 0, width * z, height * z)):
                    self.assertAlmostEqual(got, wanted, delta=2)


class TestCJKRadicals(unittest.TestCase):
    def test_radicals_are_replaced(self) -> None:
        # Kangxi radicals and the radicals of the CJK radicals supplement
        self.assertEqual(mod.replace_cjk_radicals('⽇本⽂⻑⾵'), '日本文長風')
        self.assertEqual(mod.replace_cjk_radicals('⺂⺅'), '乛亻')
        # Shared only by some Chinese fonts
        self.assertEqual(mod.replace_cjk_radicals('⻆⻣⻌⻱⺿'), '角骨辶龜艹')

    def test_other_text_is_unchanged(self) -> None:
        text = '日本文長風 한국어 English ⺌'
        self.assertEqual(mod.replace_cjk_radicals(text), text)

    def test_radicals_that_depend_on_the_language(self) -> None:
        for text, expected in {
            '⼾⿊': '戶黑',
            '⼾の⿊': '戸の黒',
            '⼾を開けると⿊い猫がいた': '戸を開けると黒い猫がいた',
            # The middle dot and prolonged sound mark are not only used in Japanese
            '⼾・⿊ー': '戶・黑ー',
            # Chinese text with a little Japanese in it
            '這是門⼾，那隻貓是⿊色的，牠在看日本の書': '這是門戶，那隻貓是黑色的，牠在看日本の書',
            '⽤⼾这⻆⾊是⿊⾊的': '用户这角色是黑色的',
            # Only the radicals show that it is Simplified Chinese
            '⽤⼾⻓⻛⿊⾊': '用户长风黑色',
        }.items():
            with self.subTest(text=text):
                self.assertEqual(mod.replace_cjk_radicals(text), expected)

    @unittest.skipUnless(shutil.which(mod.PDFTOHTML) and shutil.which(mod.PDFINFO), 'pdftohtml or pdfinfo is not available')
    def test_pdftohtml_output_has_unified_ideographs(self) -> None:
        for as_xml in (True, False):
            with self.subTest(as_xml=as_xml), TemporaryDirectory() as tdir:
                src = os.path.join(tdir, 'test.pdf')
                make_pdf(src, ['BT /F1 12 Tf 60 700 Td (AB) Tj ET'], to_unicode={'A': '⽇', 'B': '⻑'})
                out = os.path.join(tdir, 'out')
                os.mkdir(out)
                mod.pdftohtml(out, src, False, as_xml=as_xml)
                with open(os.path.join(out, 'index.' + ('xml' if as_xml else 'html')), encoding='utf-8') as f:
                    raw = f.read()
                self.assertIn('日長', raw)
                self.assertNotIn('⽇', raw)
                self.assertNotIn('⻑', raw)

    @unittest.skipUnless(shutil.which(mod.PDFTOHTML) and shutil.which(mod.PDFINFO), 'pdftohtml or pdfinfo is not available')
    def test_outline_titles_are_unchanged(self) -> None:
        # resolve_outline_pages() compares them to the titles in the PDF
        with TemporaryDirectory() as tdir:
            src = os.path.join(tdir, 'test.pdf')
            make_pdf(src, ['BT /F1 12 Tf 60 700 Td (AB) Tj ET'], outline_page=1, to_unicode={'A': '⽇', 'B': '⻑'}, outline_title='⽇')
            mod.pdftohtml(tdir, src, False, as_xml=True)
            with open(os.path.join(tdir, 'index.xml'), 'rb') as f:
                root = safe_xml_fromstring(f.read())
            self.assertEqual(root.xpath('string(//text)'), '日長')
            self.assertEqual(root.xpath('string(//outline/item)'), '⽇')


def find_tests() -> unittest.TestSuite:
    return unittest.TestSuite([
        unittest.defaultTestLoader.loadTestsFromTestCase(x) for x in (TestPageContentStats, TestInvisibleText, TestCropBox, TestCJKRadicals)
    ])


if __name__ == '__main__':
    unittest.TextTestRunner(verbosity=4).run(find_tests())
