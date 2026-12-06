#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Anthon van der Neut <A.van.der.Neut@ruamel.eu>

# this code is based on:
# Lizardtech DjVu Reference
# DjVu v3
# November 2005

import re
import struct
import sys
from collections import Counter
from itertools import pairwise
from typing import IO

# The separators of the hidden text of a page, from the DjVu v3 spec. The
# text of a paragraph ends with PARAGRAPH_END, of a line with LINE_END.
COLUMN_END = '\013'
REGION_END = '\035'
PARAGRAPH_END = '\037'
LINE_END = '\n'
# Written after the text of each page. Each page has its own text chunk, so
# the DjVu text has no page separator, and the spec does not use form feed.
PAGE_END = '\f'
# Stripped from the end and the start of the text of a page when deciding
# whether its last paragraph continues on the next page
PAGE_EDGE_CHARS = ' \t' + LINE_END + COLUMN_END + REGION_END + PARAGRAPH_END
# A page whose text ends with a letter or one of these continues on the next
# page if that starts with a lowercase letter, see page_continues()
CONTINUING_PAGE_END = frozenset(',;-\u2010\xad')
# A word split by a hyphen or a soft hyphen at the end of a line. The second
# part is not consumed, so that it can be the first part of the next match.
LINE_END_HYPHEN = re.compile(r'(?P<first>[^\W\d_]+)(?P<hyphen>[-\u2010\xad])[ \t]*\n[ \t]*(?=(?P<second>[^\W\d_]+))')
# A run of words joined by hyphens, such as mother-in-law
HYPHENATED_WORD = re.compile(r'[^\W\d_]+(?:[-\u2010][^\W\d_]+)+')
HYPHEN = re.compile(r'[-\u2010]')
WORD = re.compile(r'[^\W\d_]+')
# What ends a paragraph, and the columns and regions it is in
PARAGRAPH_SEPARATOR = re.compile(f'[{PARAGRAPH_END}{REGION_END}{COLUMN_END}]')
PAGE_NUMBER_DIGITS = re.compile(r'\d+')
# A lowercase roman numeral below 100, as numbers the pages of front matter
ROMAN_PAGE_NUMBER = re.compile(r'(?=[ivxl])(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})')
# Skipped at the start of the next page when deciding whether it continues
# the last paragraph of a page, as in: he said, / "and then
OPENING_PUNCTUATION = '"\'([{\u201c\u2018\u201e\u201a\xab\u2039'


class DjvuChunk:
    def __init__(self, buf: bytes, start: int, end: int, align: bool = True, bigendian: bool = True, inclheader: bool = False, verbose: int = 0) -> None:
        from calibre_extensions import bzzdec

        self.speedup = bzzdec
        self.subtype: bytes | None = None
        self._subchunks: list[DjvuChunk] = []
        self.buf = buf
        pos = start + 4
        self.type = buf[start:pos]
        self.align = align  # whether to align to word (2-byte) boundaries
        self.headersize = 0 if inclheader else 8
        if bigendian:
            self.strflag = b'>'
        else:
            self.strflag = b'<'
        oldpos, pos = pos, pos + 4
        self.size = struct.unpack(self.strflag + b'L', buf[oldpos:pos])[0]
        self.dataend = pos + self.size - (8 if inclheader else 0)
        if self.type == b'FORM':
            oldpos, pos = pos, pos + 4
            # print(oldpos, pos)
            self.subtype = buf[oldpos:pos]
            # self.headersize += 4
        self.datastart = pos
        if verbose > 0:
            print('found', self.type, self.subtype, pos, self.size)
        if self.type in b'FORM'.split():
            if verbose > 0:
                print(f'processing substuff {pos} {self.dataend} ({self.dataend:x})')
            numchunks = 0
            while pos < self.dataend:
                x = DjvuChunk(buf, pos, start + self.size, verbose=verbose)
                numchunks += 1
                self._subchunks.append(x)
                newpos = pos + x.size + x.headersize + (1 if (x.size % 2) else 0)
                if verbose > 0:
                    print(f'newpos {newpos} {self.dataend} ({newpos:x}, {self.dataend:x}) {x.headersize}')
                pos = newpos
            if verbose > 0:
                print(f'                  end of chunk {pos} ({pos:x})')

    def dump(self, verbose: int = 0, indent: int = 1, out: IO[bytes] | None = None, txtout: IO[bytes] | None = None, maxlevel: int = 100) -> None:
        if out:
            out.write(b'  ' * indent)
            out.write(b'%s%s [%d]\n' % (self.type, b':' + self.subtype if self.subtype else b'', self.size))
        if txtout and self.type == b'TXTz':
            txtout.write(self.speedup.decompress(self.buf[self.datastart : self.dataend]))
            txtout.write(PAGE_END.encode('ascii'))
        if txtout and self.type == b'TXTa':
            res = self.buf[self.datastart : self.dataend]
            l = 0
            for x in bytearray(res[:3]):
                l <<= 8
                l += x
            if verbose > 0 and out:
                out.write(b'%d\n' % l)
            txtout.write(res[3 : 3 + l])
            txtout.write(PAGE_END.encode('ascii'))
        if indent >= maxlevel:
            return
        for schunk in self._subchunks:
            schunk.dump(verbose=verbose, indent=indent + 1, out=out, txtout=txtout)


def page_continues(page: str, next_page: str) -> bool:
    """
    Whether the last paragraph of page continues on next_page, both stripped
    of PAGE_EDGE_CHARS. Every paragraph of a page ends with PARAGRAPH_END,
    including one cut off by the end of the page, so this is decided from the
    text: the page must end in the middle of a sentence, after a letter, a
    comma, a semicolon or a hyphen, and the next page must start with a
    lowercase letter, after any opening quotes or brackets. A page that ends
    with a page number, or a next page that starts with a running header or
    a page number, roman ones included, is not joined. Running footers that
    end with a letter are found by text_to_paragraphs().
    """
    last_para, first_para = PARAGRAPH_SEPARATOR.split(page)[-1], PARAGRAPH_SEPARATOR.split(next_page)[0]
    if ROMAN_PAGE_NUMBER.fullmatch(last_para.strip()) or ROMAN_PAGE_NUMBER.fullmatch(first_para.strip()):
        return False
    last, first = page[-1:], next_page.lstrip(OPENING_PUNCTUATION)[:1]
    return first.islower() and (last.isalpha() or last in CONTINUING_PAGE_END)


def join_line_end_hyphens(text: str) -> str:
    """
    Join the two parts of a word split at the end of a line by a hyphen or a
    soft hyphen. A soft hyphen is removed. A hyphen is removed too, as OCR
    text has no other way to mark where a word was broken, unless the word is
    a compound: the second part is capitalized, as in Anglo-Saxon, or the
    hyphenated word occurs on one line elsewhere in the text and the joined
    word does not. A kept hyphen still joins the parts without a space.
    """
    compounds: set[str] = set()
    for w in HYPHENATED_WORD.findall(text):
        parts = HYPHEN.split(w.lower())
        compounds.update(f'{a}-{b}' for a, b in pairwise(parts))
    words: set[str] | None = None

    def join(m: re.Match[str]) -> str:
        nonlocal words
        first, hyphen, second = m.group('first'), m.group('hyphen'), m.group('second')
        if hyphen == '\xad':
            return first
        if second[0].isupper():
            return first + hyphen
        if f'{first}-{second}'.lower() in compounds:
            if words is None:
                words = {w.lower() for w in WORD.findall(text)}
            if (first + second).lower() not in words:
                return first + hyphen
        return first

    return LINE_END_HYPHEN.sub(join, text)


def last_paragraph(page: str) -> str:
    """
    The last paragraph of the text of a page, lowercased, without digits,
    such as those of page numbers, and with runs of spaces as one, to find
    a running footer on every page
    """
    return ' '.join(PAGE_NUMBER_DIGITS.sub(' ', PARAGRAPH_SEPARATOR.split(page)[-1]).lower().split())


def text_to_paragraphs(raw: bytes) -> str:
    """
    Convert the text of a DjVu file, as written by DJVUFile.get_text(), to
    plain text with one paragraph per line and a blank line between
    paragraphs. A paragraph cut off by the end of a page is joined with its
    continuation on the next page, and words hyphenated at the end of a line
    are joined. A page whose last paragraph is that of another page too, as
    a running footer is, does not continue on the next page.
    """
    text = raw.decode('utf-8', 'replace')
    pages = [p for p in (page.strip(PAGE_EDGE_CHARS) for page in text.split(PAGE_END)) if p]
    last_paragraphs = Counter(last_paragraph(p) for p in pages)
    parts: list[str] = []
    for i, page in enumerate(pages):
        if i:
            prev = pages[i - 1]
            footer = last_paragraphs[last_paragraph(prev)] > 1
            parts.append(LINE_END if not footer and page_continues(prev, page) else PARAGRAPH_END)
        parts.append(page)
    text = join_line_end_hyphens(''.join(parts))
    return text.replace(LINE_END, ' ').replace(PARAGRAPH_END, '\n\n')


class DJVUFile:
    def __init__(self, instream: IO[bytes], verbose: int = 0) -> None:
        self.instream = instream
        buf = self.instream.read(4)
        assert buf == b'AT&T'
        buf = self.instream.read()
        self.dc = DjvuChunk(buf, 0, len(buf), verbose=verbose)

    def get_text(self, outfile: IO[bytes] | None = None) -> None:
        self.dc.dump(txtout=outfile)

    def dump(self, outfile: IO[bytes] | None = None, maxlevel: int = 0) -> None:
        self.dc.dump(out=outfile, maxlevel=maxlevel)


def main() -> None:
    with open(sys.argv[-1], 'rb') as r:
        f = DJVUFile(r)
    print(f.get_text(sys.stdout.buffer))


if __name__ == '__main__':
    main()
