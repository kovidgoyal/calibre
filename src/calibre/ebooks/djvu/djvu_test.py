#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Olga Bulat

import unittest
from base64 import b64decode
from io import BytesIO

from calibre.ebooks.djvu.djvu import DJVUFile, join_line_end_hyphens, text_to_paragraphs

# Two pages made with DjVuLibre 3.5.29 (cjb2, djvm and djvused set-txt), their
# text in paragraph, line and word zones: "First paragraph.", then "It was a
# fine exam- / ple of a dark and" cut off by the end of the first page and
# continued by "stormy night." on the second, then "Next para."
DOCUMENT = b64decode(
    'QVQmVEZPUk0AAAGMREpWTURJUk0AAAAkgQACAAAAPAAAAQj//+a/ih9lNQ6ifiZay5ZgpEyMBz+2eWglRk9STQAAAMNESlZVSU5G'
    'TwAAAAoAyADIGAAsARYBU2piegAAAASAtvufVFhUegAAAJn//miIiS5JoTdEh6fVucHKrC54IeUm/8xjEabaijrzett2FO+lpg2w'
    'RzQM1l7ya42VTmX425K6JDpyMxRwDDjfKLyab9viLmi/4irUtuPZ55qm4gRmGlk16eDqMfHKIWOOuBz3G7uUjnFpIJ+9qvp+9RrN'
    'zH9lmnOYg5pF6Xm/V22zvvYTyQk/T8XdJ320CBrnHumGrOCo93IARk9STQAAAIhESlZVSU5GTwAAAAoAyADIGAAsARYBU2piegAA'
    'AASAtvufVFhUegAAAF7//0SIQAlUGLtpd+t4Fk1zDkyk48d6pI5yrhhJy8Q26Ms0mq4dAYogYp9p7Q0KGDgO0UQL/6gseHGciNgv'
    'rmc6okHZsPlWTMoSw8P/0IMiIPO0AWy1fcNmbzfw4Yc/'
)


def djvu_text(*pages: str) -> bytes:
    # The text as DJVUFile.get_text() writes it, each page followed by a form feed
    return ''.join(p + '\f' for p in pages).encode('utf-8')


class TestTextToParagraphs(unittest.TestCase):
    def test_djvu_lines_and_paragraphs(self) -> None:
        raw = djvu_text('First line\nof a paragraph.\037Second paragraph.\037')
        self.assertEqual(text_to_paragraphs(raw), 'First line of a paragraph.\n\nSecond paragraph.')

    def test_djvu_paragraph_continues_on_next_page(self) -> None:
        raw = djvu_text('It was a dark and\037', 'stormy night.\037')
        self.assertEqual(text_to_paragraphs(raw), 'It was a dark and stormy night.')
        raw = djvu_text('It was dark,\013\035\037\n', ' and stormy.\037')
        self.assertEqual(text_to_paragraphs(raw), 'It was dark, and stormy.')

    def test_djvu_paragraph_ends_with_page(self) -> None:
        for end in '.!?:"”’)':
            raw = djvu_text(f'The end{end}\037', 'then more.\037')
            self.assertEqual(text_to_paragraphs(raw), f'The end{end}\n\nthen more.', end)
        # The next page starts with a capital, a digit or a running header
        for start in ('The next', '12 the next', 'CHAPTER TWO'):
            raw = djvu_text('words and\037', start + '\037')
            self.assertEqual(text_to_paragraphs(raw), f'words and\n\n{start}', start)
        # The page ends with a page number
        raw = djvu_text('words and\03717\037', 'more words\037')
        self.assertEqual(text_to_paragraphs(raw), 'words and\n\n17\n\nmore words')
        # A roman page number, at the end of the page or the start of the next
        raw = djvu_text('words and\037xii\037', 'more words\037')
        self.assertEqual(text_to_paragraphs(raw), 'words and\n\nxii\n\nmore words')
        raw = djvu_text('words and\037', 'xiv\037more words\037')
        self.assertEqual(text_to_paragraphs(raw), 'words and\n\nxiv\n\nmore words')

    def test_djvu_next_page_starts_with_punctuation(self) -> None:
        for start in ('"and', '“and', '(and'):
            raw = djvu_text('he said,\037', f'{start} left.\037')
            self.assertEqual(text_to_paragraphs(raw), f'he said, {start} left.', start)

    def test_djvu_text_of_a_file(self) -> None:
        out = BytesIO()
        DJVUFile(BytesIO(DOCUMENT)).get_text(out)
        # DjVuLibre ends each line with a space before the line break, which
        # clean_txt() collapses later
        paragraphs = [' '.join(p.split()) for p in text_to_paragraphs(out.getvalue()).split('\n\n')]
        self.assertEqual(paragraphs, ['First paragraph.', 'It was a fine example of a dark and stormy night.', 'Next para.'])

    def test_djvu_running_footer(self) -> None:
        # A footer that ends with a letter, the same on every page, ends the
        # page's text rather than joining the next page's
        raw = djvu_text('The end.\037The Hobbit\037', 'stormy night.\037The Hobbit\037', 'more words.\037')
        self.assertEqual(text_to_paragraphs(raw), 'The end.\n\nThe Hobbit\n\nstormy night.\n\nThe Hobbit\n\nmore words.')
        # Its page numbers do not make it differ
        raw = djvu_text('words and\037Chapter 3 page 12\037', 'more\037Chapter 3 page 13\037', 'more.\037')
        self.assertEqual(text_to_paragraphs(raw), 'words and\n\nChapter 3 page 12\n\nmore\n\nChapter 3 page 13\n\nmore.')

    def test_djvu_empty_pages(self) -> None:
        raw = djvu_text('It was a dark and\037', '', '\037\n', 'stormy night.\037')
        self.assertEqual(text_to_paragraphs(raw), 'It was a dark and stormy night.')
        self.assertEqual(text_to_paragraphs(djvu_text('', '\037')), '')

    def test_djvu_hyphen_at_page_end(self) -> None:
        raw = djvu_text('a fine exam-\037', 'ple of it.\037')
        self.assertEqual(text_to_paragraphs(raw), 'a fine example of it.')

    def test_djvu_hyphen_at_paragraph_end_is_kept(self) -> None:
        raw = djvu_text('a list of items -\037and more\037')
        self.assertEqual(text_to_paragraphs(raw), 'a list of items -\n\nand more')


class TestJoinLineEndHyphens(unittest.TestCase):
    def test_djvu_hyphen_joins_word(self) -> None:
        self.assertEqual(join_line_end_hyphens('an exam-\nple'), 'an example')
        self.assertEqual(join_line_end_hyphens('an exam‐ \n ple'), 'an example')
        self.assertEqual(join_line_end_hyphens('an exam\xad\nple'), 'an example')
        self.assertEqual(join_line_end_hyphens('über-\nschüssig'), 'überschüssig')

    def test_djvu_hyphen_on_consecutive_lines(self) -> None:
        self.assertEqual(join_line_end_hyphens('in-\ncompre-\nhensible'), 'incomprehensible')

    def test_djvu_compound_keeps_hyphen(self) -> None:
        self.assertEqual(join_line_end_hyphens('the Anglo-\nSaxon'), 'the Anglo-Saxon')
        self.assertEqual(join_line_end_hyphens('self-aware and self-\naware'), 'self-aware and self-aware')
        # Every part of a compound of more than two words
        self.assertEqual(join_line_end_hyphens('mother-in-law and mother-in-\nlaw'), 'mother-in-law and mother-in-law')
        self.assertEqual(join_line_end_hyphens('mother-in-law and mother-\nin-law'), 'mother-in-law and mother-in-law')
        # The joined word occurs too, so the hyphen splits the word
        self.assertEqual(join_line_end_hyphens('re-enter, reenter and re-\nenter'), 're-enter, reenter and reenter')
        # A soft hyphen is never part of a word
        self.assertEqual(join_line_end_hyphens('self-aware and self\xad\naware'), 'self-aware and selfaware')

    def test_djvu_not_a_word_break(self) -> None:
        for text in ('pages 10-\n12', 'a -\nb', 'a-\n- b', 'word-\n\x1fnext', 'word-'):
            self.assertEqual(join_line_end_hyphens(text), text)


def find_tests() -> unittest.TestSuite:
    return unittest.TestSuite([unittest.defaultTestLoader.loadTestsFromTestCase(c) for c in (TestTextToParagraphs, TestJoinLineEndHyphens)])


if __name__ == '__main__':
    unittest.TextTestRunner(verbosity=4).run(find_tests())
