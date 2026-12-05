#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Olga Bulat

import unittest

from calibre.ebooks.djvu.djvu import join_line_end_hyphens, text_to_paragraphs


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
