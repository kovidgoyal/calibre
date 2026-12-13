#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import unittest

from calibre.utils.formatter_functions import FormatterUserFunction, StoredObjectType, TranslatedStringWithRaw, formatter_functions


class TestFormatterFunctionDocs(unittest.TestCase):
    ae = unittest.TestCase.assertEqual

    def test_builtin_docs_keep_raw_variants(self) -> None:
        # The documentation viewers and editors rely on the untranslated
        # variants of the docs of builtin functions
        for name, func in formatter_functions().get_builtins().items():
            self.assertIsInstance(func.doc, TranslatedStringWithRaw, f'Failed for: {name}')

    def test_aliases_in_docs(self) -> None:
        builtins = formatter_functions().get_builtins()
        doc = builtins['list_union'].doc
        self.assertIsInstance(doc, TranslatedStringWithRaw)
        expected = 'items in the returned list.\n\nAliases: ``merge_lists()``, ``list_union()``'
        for variant in (doc, doc.raw_english, doc.raw_other, doc.formatted_english, doc.formatted_other):
            self.assertTrue(variant.endswith(expected), variant[-len(expected) * 2 :])
        self.assertNotIn('Aliases:', builtins['strcmp'].doc)

    def test_append_preserves_format_state(self) -> None:
        t = TranslatedStringWithRaw('a {0}\n', 'b {0}\n', 'a {0}\n', 'b {0}\n', 'm').format('x')
        v = t.with_paragraph_appended('E', 'O')
        self.ae((v, v.raw_english, v.raw_other, v.formatted_english, v.msgid), ('b x\n\nO', 'a {0}\n\nE', 'b {0}\n\nO', 'a x\n\nE', 'm'))
        self.ae(v.format_again('{0}'), 'x')

    def test_user_function_doc(self) -> None:
        f = FormatterUserFunction('f', 'some doc\n', 0, 'program:1', StoredObjectType.StoredGPMTemplate)
        self.ae(f.doc, 'some doc\n')
        f.aliases = ['g']
        self.ae(f.doc, 'some doc\n\nAliases: ``g()``, ``f()``')

    def test_print_returns_first_argument(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO

        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])
        with redirect_stdout(StringIO()):
            for template in ('{title:print()}', 'program: print($title)'):
                self.ae(SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi), 'Test book', template)

    def test_globals_default_only_evaluated_when_needed(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])

        def t(template: str, global_vars: dict[str, str] | None = None) -> str:
            return SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi, global_vars=global_vars)

        self.ae(t("program: m = 'u'; globals(x=(m='e')); x & '/' & m", {'x': 'p'}), 'p/u')
        self.ae(t("program: m = 'u'; globals(x=(m='e')); x & '/' & m", {}), 'e/e')
        self.ae(t('program: globals(x=missing_variable); x', {'x': 'p'}), 'p')
        self.ae(t("program: x = 'p'; m = 'u'; set_globals(x=(m='e')); x & '/' & m", {}), 'p/u')
        self.ae(t("program: m = 'u'; set_globals(x=(m='e')); globals(x); x & '/' & m", {}), 'e/e')

    def test_with_missing_htiw_error(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])
        res = SafeFormat().safe_format('program: with 1: $title', mi, 'TEMPLATE ERROR', mi)
        self.assertIn("'with' statement: missing the closing 'htiw'", res)

    def test_list_field_ops_on_empty_formats(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])

        def t(template: str) -> str:
            return SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi)

        self.ae(t("program: list_count_field('formats')"), '0')
        self.ae(t("program: '^TXT$' inlist_field 'formats'"), '')
        self.assertIn('not a list', t("program: list_count_field('title')"))
        mi.formats = ['TXT']
        self.ae(t("program: list_count_field('formats')"), '1')
        self.ae(t("program: '^TXT$' inlist_field 'formats'"), '1')

    def test_re_group_nested(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])

        def t(template: str) -> str:
            return SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi)

        self.ae(t('program: re_group("A12", "^(A([0-9]+))(B)?$", "", "{$}", "x")'), '12')
        self.ae(t('program: list_re_group("A12,A34", ",", "A", "^(A([0-9]+))$", "", "{$}")'), '12, 34')

    def test_language_codes(self) -> None:
        from unittest.mock import patch

        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])

        def t(template: str) -> str:
            return SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi)

        self.ae(t('program: language_codes("English, xyzzy, fr")'), 'eng, fra')
        with patch('calibre.utils.formatter_functions.reverse_lang_map_for_ui', return_value={'Svenska': 'swe'}):
            self.ae(t('program: language_codes("English, Svenska")'), 'eng, swe')

    def test_encode_for_url_error_names_function(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])
        r = SafeFormat().safe_format("program: encode_for_url('a b', 2)", mi, 'TEMPLATE ERROR', mi)
        self.assertIn('In encode_for_url the second argument', r)
        self.ae(SafeFormat().safe_format("program: encode_for_url('a b', 1)", mi, 'TEMPLATE ERROR', mi), 'a%20b')

    def test_format_number_large_integers(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])

        def t(template: str) -> str:
            return SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi)

        self.ae(t("program: format_number('9007199254740993', 'd')"), '9007199254740993')
        self.ae(t("program: format_number('1234567890123456789', '{0:,d}')"), '1,234,567,890,123,456,789')
        self.ae(t("program: format_number('3.0', 'd')"), '3')
        self.ae(t("program: format_number('3.6', 'd')"), '')
        self.ae(t("program: format_number('3.6', '.2f')"), '3.60')

    def test_format_duration_negative(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])

        def t(template: str) -> str:
            return SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi)

        self.ae(t("program: format_duration(1, '[h][m][s]')"), '1s')
        self.ae(t("program: format_duration(-1, '[h][m][s]')"), '-1s')
        self.ae(t("program: format_duration(-1, '[m][s]')"), '-1s')
        self.ae(t("program: format_duration(-60, '[m][s]')"), '-1m 0s')
        self.ae(t("program: format_duration(-3601, 'T: [H][M][S]')"), 'T: -1h 0m 1s')
        self.ae(t("program: format_duration(-176420, '[h][m][s]', 'd')"), '-1h 0m 20s')
        self.ae(t("program: format_duration(-0.4, '[m][s]')"), '0s')

    def test_format_date_field_undefined_date(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat
        from calibre.utils.date import UNDEFINED_DATE

        mi = Metadata('Test book', ['Author'])
        mi.pubdate = UNDEFINED_DATE
        for fmt in ('yyyy-MM-dd', 'iso', 'to_number', 'from_number:iso'):
            self.ae(SafeFormat().safe_format(f"program: format_date_field('pubdate', '{fmt}')", mi, 'TEMPLATE ERROR', mi), '', fmt)

    def test_range_non_integer_arguments(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])

        def t(template: str) -> str:
            return SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi)

        for arg in ('add(1, 2)', '3.5', '1+2'):
            self.ae(t(f'program: range({arg})'), '0, 1, 2', arg)
            self.ae(t(f'program: for i in range({arg}): i rof'), '2', arg)

    def test_eval_variable_case(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])

        def t(template: str) -> str:
            return SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi)

        self.ae(t("program: myname = 'First'; myName = 'Second'; eval('[[myName]]')"), 'Second')
        self.ae(t("program: myname = 'First'; myName = 'Second'; eval('[[myname]]')"), 'First')
        self.ae(t("program: myName = 'Second'; eval('[[myName]]')"), 'Second')
        self.ae(t("program: myname = 'First'; eval('[[myName]]')"), 'First')
        self.ae(t("program: x = 4; eval('program: add($x, 2)')"), '6.0')

    def test_lookup_and_extra_file_names_argument_errors(self) -> None:
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Test book', ['Author'])
        mi.publisher = 'Pub'

        def t(template: str) -> str:
            return SafeFormat().safe_format(template, mi, 'TEMPLATE ERROR', mi)

        for args in ("'x', 'x', 'title', 'y', 'publisher'", "'x'", ''):
            self.assertIn('fallback key', t(f'program: lookup({args})'), args)
        self.ae(t("program: lookup('x', 'x', 'title', 'y', 'publisher', 'authors')"), 'Test book')
        self.ae(t("program: lookup('y', 'x', 'title', 'y', 'publisher', 'authors')"), 'Pub')
        self.ae(t("program: lookup('x', 'authors')"), 'Author')
        self.ae(t("program: lookup('', 'title', 'publisher')"), 'Pub')
        for args in ("',', 'txt', 'extra'", ''):
            r = t(f'program: extra_file_names({args})')
            self.assertIn('extra_file_names() requires a separator', r, args)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestFormatterFunctionDocs)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
