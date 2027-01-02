#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

import sys
import unittest
from contextlib import contextmanager
from typing import TYPE_CHECKING

from calibre.utils import icu
from polyglot.builtins import cmp

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from calibre_extensions.icu import Collator


@contextmanager
def make_collation_func[F](
    name: str,
    locale: str,
    numeric: bool = True,
    maker: Callable[..., F] = icu.make_sort_key_func,  # ty: ignore[invalid-parameter-default]
    func: str = 'strcmp',
) -> Generator[F]:
    def coll() -> Collator:
        ans = icu._icu.Collator(locale)
        ans.numeric = numeric
        return ans

    yield maker(coll, func)


class TestICU(unittest.TestCase):
    ae = unittest.TestCase.assertEqual
    ane = unittest.TestCase.assertNotEqual

    def setUp(self) -> None:
        icu.change_locale('en')

    def test_sorting(self) -> None:
        "Test the various sorting APIs"
        german = '''Sonntag Montag Dienstag Januar Februar März Fuße Fluße Flusse flusse fluße flüße flüsse'''.split()
        german_good = '''Dienstag Februar flusse Flusse fluße Fluße flüsse flüße Fuße Januar März Montag Sonntag'''.split()
        french = '''dimanche lundi mardi janvier février mars déjà Meme deja même dejà bpef bœg Boef Mémé bœf boef bnef pêche pèché pêché pêche pêché'''.split()
        french_good = (
            '''bnef boef Boef bœf bœg bpef deja dejà déjà dimanche février janvier lundi mardi mars Meme Mémé même pèché pêche pêche pêché pêché'''.split()
        )

        # Test corner cases
        sort_key = icu.sort_key
        s = '\U0001f431'
        self.ae(
            sort_key(s),
            sort_key(s.encode(sys.getdefaultencoding())),
            'UTF-8 encoded object not correctly decoded to generate sort key',
        )
        self.ae(s.encode('utf-16'), s.encode('utf-16'), 'Undecodable bytestring not returned as itself')
        self.ae(b'', sort_key(None))
        self.ae(0, icu.strcmp(None, b''))
        self.ae(0, icu.strcmp(s, s.encode(sys.getdefaultencoding())))

        # Test locales
        with make_collation_func('dsk', 'de', maker=icu.make_sort_key_func, func='sort_key') as dsk:
            self.ae(german_good, sorted(german, key=dsk))
            with make_collation_func('dcmp', 'de', maker=icu.make_two_arg_func, func='strcmp') as dcmp:
                for x in german:
                    for y in german:
                        self.ae(cmp(dsk(x), dsk(y)), dcmp(x, y))

        with make_collation_func('fsk', 'fr', maker=icu.make_sort_key_func, func='sort_key') as fsk:
            self.ae(french_good, sorted(french, key=fsk))
            with make_collation_func('fcmp', 'fr', maker=icu.make_two_arg_func) as fcmp:
                for x in french:
                    for y in french:
                        self.ae(cmp(fsk(x), fsk(y)), fcmp(x, y))

        with make_collation_func('ssk', 'es', maker=icu.make_sort_key_func, func='sort_key') as ssk:
            self.assertNotEqual(ssk('peña'), ssk('pena'))
            with make_collation_func('scmp', 'es', maker=icu.make_two_arg_func) as scmp:
                self.assertNotEqual(0, scmp('pena', 'peña'))

        for k, v in {'pèché': 'peche', 'flüße': 'Flusse', 'Štepánek': 'ŠtepaneK'}.items():
            self.ae(0, icu.primary_strcmp(k, v))

        # Test different types of collation
        self.ae(icu.primary_sort_key('Aä'), icu.primary_sort_key('aa'))
        self.assertLess(icu.numeric_sort_key('something 2'), icu.numeric_sort_key('something 11'))
        self.assertLess(icu.case_sensitive_sort_key('A'), icu.case_sensitive_sort_key('a'))
        self.ae(0, icu.strcmp('a', 'A'))
        self.ae(cmp('a', 'A'), icu.case_sensitive_strcmp('a', 'A'))
        self.ae(0, icu.primary_strcmp('ä', 'A'))

    def test_change_case(self) -> None:
        "Test the various ways of changing the case"
        from calibre.utils.titlecase import titlecase

        # Test corner cases
        self.ae('A', icu.upper(b'a'))
        for x in ('', None, False, 1):
            self.ae(x, icu.capitalize(x))  # ty: ignore[invalid-argument-type]

        for x in ('a', "Alice's code", "macdonald's machIne", '02 the wars'):
            self.ae(icu.upper(x), x.upper())
            self.ae(icu.lower(x), x.lower())
            # ICU's title case algorithm is different from ours, when there are
            # capitals inside words
            self.ae(icu.title_case(x), titlecase(x).replace('machIne', 'Machine'))
            self.ae(icu.capitalize(x), x[0].upper() + x[1:].lower())
            self.ae(icu.swapcase(x), x.swapcase())

        # Georgian has upper case letters that are used only in all caps text,
        # they must not be used to capitalize words
        x = '"თბილისი" ქუთაისი-ფოთი'
        for y in (x, icu.upper(x)):
            self.ae(icu.capitalize(y), x)
            self.ae(titlecase(y), x)
        # Repair text in which only the first letters are upper case
        y = 'Თბილისი-Ქუთაისი'
        self.ae(icu.capitalize(y), 'თბილისი-ქუთაისი')
        self.ae(titlecase(y), 'თბილისი-ქუთაისი')
        # All caps words in otherwise mixed case text are preserved
        self.ae(titlecase('a ᲗᲑ'), 'A ᲗᲑ')

        # Curly quotes and apostrophes are treated the same as straight ones
        for x, y in {
            '"the end" of an era': '"The End" of an Era',
            '“the end” of an era': '“The End” of an Era',
            '«the end» of an era': '«The End» of an Era',
            '„a“ is for ‹apple›': '„A“ Is for ‹Apple›',
            "pat o'brien": "Pat O'Brien",
            'pat o’brien': 'Pat O’Brien',
            'PAT O’BRIEN': 'Pat O’Brien',
            "cross the o's": "Cross the O's",
            'dot the l’s': 'Dot the L’s',
            'don’t, “iPhone”': 'Don’t, “iPhone”',
            '¿dónde estás? ¡aquí!': '¿Dónde Estás? ¡Aquí!',
        }.items():
            self.ae(titlecase(x), y)

        # CJK brackets are punctuation too, so the word after them is title cased
        for x, y in {
            '「hello world」': '「Hello World」',
            '『the lord of the rings』': '『The Lord of the Rings』',
            '（hello）': '（Hello）',
            '｢hello world｣': '｢Hello World｣',
            '〖the end〗': '〖The End〗',
            '〝the end〟': '〝The End〟',
        }.items():
            self.ae(titlecase(x), y)

        # Other characters whose title case differs from their upper case
        for x, y in {'ǆa': 'ǅa', 'ﬁsh': 'Fish', 'éa': 'Éa'}.items():
            self.ae(icu.capitalize(x), y)
            self.ae(titlecase(x), y)

        # The rest of the string is lower cased with the whole string as context,
        # which decides which form of the Greek final sigma to use
        for x, y in {'ΩΣ': 'Ως', 'ΑΣ': 'Ας', 'ΟΔΟΣ': 'Οδος', 'ΩΣ ΩΣ': 'Ως ως', '(Σ)': '(σ)', 'Σ': 'Σ', 'ΣΑ': 'Σα'}.items():
            self.ae(icu.capitalize(x), y)

        # Characters outside the BMP, expanding case mappings and non strings
        class Str(str):
            pass

        for x, y in {'': '', '𐐨𐐀': '𐐀𐐨', 'İİİ': 'İi̇i̇', Str('aB'): 'Ab'}.items():
            self.ae(icu.capitalize(x), y)
        for x in (None, 1, b'ab'):
            self.assertIs(icu.capitalize(x), x)  # ty: ignore[invalid-argument-type]

        # The title case of a letter depends on the locale
        try:
            for locale, y in (('tr', 'İi'), ('en', 'Ii'), ('el', 'Ii')):
                icu.change_locale(locale)
                self.ae(icu.capitalize('ii'), y)
                self.ae(icu.capitalize('άa'), 'Άa')
            # The dot of a decomposed İ must not be lost
            for locale, y in (('tr', 'İi'), ('az', 'İi'), ('en', 'I\u0307i')):
                icu.change_locale(locale)
                self.ae(icu.capitalize('I\u0307I\u0307' if locale != 'en' else 'I\u0307I'), y)
            # In Dutch ij is a single letter
            for locale, y in (('nl', 'IJs'), ('en', 'Ijs')):
                icu.change_locale(locale)
                self.ae(icu.capitalize('ijS'), y)
        finally:
            icu.change_locale('en')

    def test_find(self) -> None:
        "Test searching for substrings"
        self.ae((1, 1), icu.find(b'a', b'1ab'))
        self.ae((1, 1), icu.find('\U0001f431', 'x\U0001f431x'))
        self.ae((1, 1), icu.find('y', '\U0001f431y'))
        self.ae((0, 4), icu.primary_find('pena', 'peña'))
        for k, v in {'pèché': 'peche', 'flüße': 'Flusse', 'Štepánek': 'ŠtepaneK'}.items():
            self.ae((1, len(k)), icu.primary_find(v, ' ' + k), f'Failed to find {v} in {k}')
        self.assertTrue(icu.startswith(b'abc', b'ab'))
        self.assertTrue(icu.startswith('abc', 'abc'))
        self.assertFalse(icu.startswith('xyz', 'a'))
        self.assertTrue(icu.startswith('xxx', ''))
        self.assertTrue(icu.primary_startswith('pena', 'peña'))
        # test startswith with codepoint offset
        c = icu.collator()
        self.assertTrue(c.startswith('abcdef', 'cd', 2))
        self.assertFalse(c.startswith('abcdef', 'cd', 3))
        self.assertTrue(c.startswith('abcdef', '', 3))
        self.assertFalse(c.startswith('abcdef', 'ab', 10))
        self.assertTrue(c.startswith('abc', 'a', 0))
        self.assertTrue(c.startswith('abc', '', 3))  # offset at end of string, empty prefix matches
        self.assertFalse(c.startswith('abc', 'x', 3))  # offset at end of string, non-empty prefix fails
        # offset counts codepoints, so emoji (2 UTF-16 units) counts as 1
        self.assertTrue(c.startswith('x\U0001f431yz', 'y', 2))
        self.assertFalse(c.startswith('x\U0001f431yz', 'y', 1))
        self.assertTrue(icu.contains('\U0001f431', '\U0001f431'))
        self.assertTrue(icu.contains('something', 'some other something else'))
        self.assertTrue(icu.contains('', 'a'))
        self.assertTrue(icu.contains('', ''))
        self.assertFalse(icu.contains('xxx', 'xx'))
        self.assertTrue(icu.primary_contains('pena', 'peña'))
        x = icu.primary_collator()
        self.ae(x.get_attribute(icu._icu.UCOL_STRENGTH), icu._icu.UCOL_PRIMARY)
        self.ae((0, 4), icu.primary_no_punc_find('pena"', 'peña'))
        self.ae((0, 13), icu.primary_no_punc_find('typographers', 'typographer’s'))
        self.ae((0, 7), icu.primary_no_punc_find('abcd', 'a\u00adb\u200cc\u200dd'))
        self.ae((0, 5), icu.primary_no_punc_find('abcd', 'ab cd'))
        # test find all
        m = []
        haystack = 'a𝄞ShuffleX'

        def a(p: int, l: int) -> None:
            return m.append(haystack[p : p + l])

        icu.primary_collator_without_punctuation().find_all('shuffle', haystack, a)
        self.ae(m, ['Shuffle'])
        del m[:]
        haystack = 'a a🐱a'
        icu.primary_collator_without_punctuation().find_all('a', haystack, a)
        self.ae(m, ['a', 'a', 'a'])
        # test find whole words
        c = icu.primary_collator_without_punctuation()
        self.ae(c.find('a', 'abc a bc'), (0, 1))
        self.ae(c.find('a', 'abc a bc', True), (4, 1))
        self.ae(c.find('pena', 'a peñaabc peña', True), (10, 4))

    def test_ascii_search_fast_path(self) -> None:
        "Test that the ASCII fast path for contains searches agrees with ICU"

        def check(q: str, texts: Iterable[str]) -> None:
            m = icu.ascii_primary_no_punc_matcher(q)
            self.assertIsNotNone(m, f'No fast path for the ASCII query: {q!r}')
            for text in texts:
                self.ae(bool(icu.primary_no_punc_contains(q, text)), m(text), f'Fast path differs from ICU for {q!r} in {text!r}')  # ty: ignore[not-callable]

        # queries for which there must be no fast path
        for q in ('peña', 'typographer’s', '\U0001f431'):  # not ASCII
            self.assertIsNone(icu.ascii_primary_no_punc_matcher(q))
        for q in ('', '-', ' ', '\t', '...', '\0', ' - '):  # nothing left after dropping ignored chars
            self.assertIsNone(icu.ascii_primary_no_punc_matcher(q))

        texts = (
            '',
            'ab cd',
            'AB-CD',
            'abcd',
            "O'Brien, Flann",
            'obrien',
            'c++ in 21 days',
            'c in 21 days',
            'a$b',
            'a_b',
            '50% off',
            'x\ty',
            'Sci-Fi & Fantasy #1',
            # characters the collator does not ignore
            'a+b',
            'a=b',
            'a<b>c',
            'a^b`c|d~e',
            # control characters, which the collator ignores
            'a\0b',
            '\0abcd\0',
            'a\x01b\x02c',
            'ab\ncd',
            'a\x7fb',
        )
        for q in (
            'abcd',
            'ab cd',
            "o'brien",
            'c++',
            '$',
            'a b',
            '50%',
            '#1',
            'sci fi',
            'xy',
            'z',
            'fi&fa',
            'a+b',
            'a=b',
            'a<b>c',
            '^',
            'a b c d',
            'ab',
            'A\0B',
            'a\x01b',
            'ab cd ',
        ):
            check(q, texts)

        # a randomised differential test against ICU
        import random

        rnd = random.Random(0xC411B7E)
        alphabet = 'abABxy019 -\'.$+&#/\t\0\x01~=|`^<>%!,;:()[]{}?@_*"\\'
        for i in range(5000):
            q = ''.join(rnd.choice(alphabet) for _ in range(rnd.randint(1, 5)))
            m = icu.ascii_primary_no_punc_matcher(q)
            if m is None:
                continue
            text = ''.join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 8)))
            self.ae(bool(icu.primary_no_punc_contains(q, text)), m(text), f'Fast path differs from ICU for {q!r} in {text!r}')

    def test_ascii_search_fast_path_locales(self) -> None:
        "Test that the ASCII fast path is disabled for locales where it does not apply"
        try:
            # ch is a contraction in Czech and Slovak, and i/I do not compare
            # equal at primary strength in Turkish and Azerbaijani
            for locale in ('cs', 'sk', 'tr', 'az'):
                icu.change_locale(locale)
                self.assertIsNone(icu.ascii_primary_no_punc_matcher('ch'), f'The ASCII fast path must be disabled for the locale: {locale}')
            # whatever the locale, the fast path must agree with ICU
            for locale in ('en', 'de', 'fr', 'es', 'cs', 'tr', 'ja', 'ru'):
                icu.change_locale(locale)
                for q in ('ch', 'i', 'ii', 'ae', 'oe', 'ss', 'aa', 'x'):
                    m = icu.ascii_primary_no_punc_matcher(q)
                    if m is None:
                        continue
                    for text in ('ch', 'CH', 'I', 'i', 'II', 'ae', 'Æ', 'oe', 'ss', 'ß', 'aa', 'å', 'x', 'chi', 'a-i'):
                        if not text.isascii():
                            continue
                        self.ae(
                            bool(icu.primary_no_punc_contains(q, text)),
                            m(text),
                            f'Fast path differs from ICU for {q!r} in {text!r} in the locale: {locale}',
                        )
            # cached matchers must not survive a locale change
            icu.change_locale('en')
            self.assertIsNotNone(icu.ascii_primary_no_punc_matcher('ch'))
            icu.change_locale('cs')
            self.assertIsNone(icu.ascii_primary_no_punc_matcher('ch'))
        finally:
            icu.change_locale('en')

    def test_collation_order(self) -> None:
        "Testing collation ordering"
        for group in [
            (self.ae, ('Šaa', 'Smith', 'Solženicyn', 'Štepánek')),
            (self.ae, ('11', '011')),
            (self.ane, ('2', '1')),
            (self.ae, ('100 Smith', '0100 Smith')),
        ]:
            last = None
            assert_func = group[0]
            for x in group[1]:
                order, _ = icu.numeric_collator().collation_order(x)
                if last is not None:
                    assert_func(last, order, f'Order for {x} not correct: {last} != {order}')
                last = order

        self.ae(
            dict(icu.partition_by_first_letter(['A1', '', 'a1', '\U0001f431', '\U0001f431x'])),
            {' ': [''], 'A': ['A1', 'a1'], '\U0001f431': ['\U0001f431', '\U0001f431x']},
        )

    def test_collation_order_for_partitioning(self) -> None:
        "Testing collation ordering for partitioning"
        for group in [
            (self.ae, ('Smith', 'Šaa', 'Solženicyn', 'Štepánek')),
            (self.ane, ('11', '011')),
            (self.ae, ('102 Smith', '100 Smith')),
            (self.ane, ('100 Smith', '0100 Smith')),
        ]:
            last = None
            assert_func = group[0]
            for x in group[1]:
                order, _ = icu.non_numeric_sort_collator().collation_order(x)
                if last is not None:
                    assert_func(last, order, f'Order for {x} not correct: {last} != {order}')
                last = order

        self.ae(
            dict(icu.partition_by_first_letter(['A1', '', 'a1', '\U0001f431', '\U0001f431x'])),
            {' ': [''], 'A': ['A1', 'a1'], '\U0001f431': ['\U0001f431', '\U0001f431x']},
        )

    def test_roundtrip(self) -> None:
        "Test roundtripping"
        for r in ('xxx\0\u2219\U0001f431xxx', '\0', '', 'simple'):
            self.ae(r, icu._icu.roundtrip(r))
        self.ae(icu._icu.roundtrip('\ud8e81'), '\ufffd1')
        self.ae(icu._icu.roundtrip('\udc01\ud8e8'), '\ufffd\ufffd')
        for x, l in [('', 0), ('a', 1), ('\U0001f431', 1)]:
            self.ae(icu._icu.string_length(x), l)
        for x, l in [('', 0), ('a', 1), ('\U0001f431', 2)]:
            self.ae(icu._icu.utf16_length(x), l)
        self.ae(icu._icu.chr(0x1F431), '\U0001f431')
        self.ae(icu._icu.ord_string('abc' * 100), tuple(map(ord, 'abc' * 100)))
        self.ae(icu._icu.ord_string('\U0001f431'), (0x1F431,))

    def test_character_name(self) -> None:
        "Test character naming"
        from calibre.utils.unicode_names import character_name_from_code

        for q, e in {'\U0001f431': 'CAT FACE'}.items():
            self.ae(icu.character_name(q), e)
            self.ae(character_name_from_code(icu.ord_string(q)[0]), e)

    def test_contractions(self) -> None:
        "Test contractions"
        self.skipTest('Skipping as this depends too much on ICU version')
        c = icu._icu.Collator('cs')
        self.ae(
            icu.contractions(c),
            frozenset({
                'Z\u030c',
                'z\u030c',
                'Ch',
                'C\u030c',
                'ch',
                'cH',
                'c\u030c',
                's\u030c',
                'r\u030c',
                'CH',
                'S\u030c',
                'R\u030c',
            }),
        )

    def test_break_iterator(self) -> None:
        "Test the break iterator"
        from calibre.spell.break_iterator import count_words, index_of, split_into_words_and_positions
        from calibre.spell.break_iterator import split_into_words as split

        for q in (
            'one two three',
            ' one two three',
            'one\ntwo  three ',
        ):
            self.ae(split(str(q)), ['one', 'two', 'three'], f'Failed to split: {q!r}')
        self.ae(split("I I'm"), ['I', "I'm"])
        self.ae(split('out-of-the-box'), ['out-of-the-box'])
        self.ae(split('-one two-'), ['-one', 'two-'])
        self.ae(split('-one a-b-c-d e'), ['-one', 'a-b-c-d', 'e'])
        self.ae(split('-one -a-b-c-d- e'), ['-one', '-a-b-c-d-', 'e'])
        self.ae(split_into_words_and_positions('one \U0001f431 three'), [(0, 3), (6, 5)])
        self.ae(count_words('a b c d e f'), 6)
        # Test iter_breaks() and iter_positions()
        from calibre_extensions import icu as _icu

        it = _icu.BreakIterator(_icu.UBRK_WORD, 'en')
        it.set_text('one two three')
        self.ae(list(it.iter_breaks()), [(0, 3), (4, 3), (8, 5)])
        it.set_text('one two three')
        self.ae(list(it.iter_positions()), [0, 4, 8])
        # Test with hyphenated words
        it.set_text('out-of-the-box')
        self.ae(list(it.iter_breaks()), [(0, 14)])
        it.set_text('out-of-the-box')
        self.ae(list(it.iter_positions()), [0])
        # Test with surrogate pairs (emoji)
        it.set_text('one \U0001f431 three')
        self.ae(list(it.iter_breaks()), [(0, 3), (6, 5)])
        it.set_text('one \U0001f431 three')
        self.ae(list(it.iter_positions()), [0, 6])
        for needle, haystack, pos in (
            ('word', 'a word b', 2),
            ('word', 'a word', 2),
            ('one-two', 'a one-two punch', 2),
            ('one-two', 'one-two punch', 0),
            ('one-two', 'one-two', 0),
            ('one', 'one-two one', 8),
            ('one-two', 'one-two-three one-two', 14),
            ('one', 'onet one', 5),
            ('two', 'one-two two', 8),
            ('two', 'two-one two', 8),
            ('-two', 'one-two -two', 8),
            ('-two', 'two', -1),
            ('i', 'i', 0),
            ('i', 'six i', 4),
            ('i', '', -1),
            ('', '', -1),
            ('', 'i', -1),
            ('i', 'six clicks', -1),
            ('i', '\U0001f431 i', 2),
            ('-a', 'b -a', 2),
            ('a-', 'a-b a- d', 4),
            ('-a-', 'b -a -a-', 5),
            ('-a-', '-a-', 0),
            ('-a-', 'a-', -1),
            ('-a-', '-a', -1),
            ('-a-', 'a', -1),
            ('a-', 'a-', 0),
            ('-a', '-a', 0),
            ('a-b-c-', 'a-b-c-d', -1),
            ('a-b-c-', 'a-b-c-.', 0),
            ('a-b-c-', 'a-b-c-d a-b-c- d', 8),
        ):
            fpos = index_of(needle, haystack)
            self.ae(pos, fpos, f'Failed to find index of {needle!r} in {haystack!r} ({pos} != {fpos})')

        # Test extra word break characters
        # Use 'X' (a letter) as extra break char: ICU treats "fooXbar" as one word,
        # but with extra 'X' it is split into "foo" and "bar".
        it_x = _icu.BreakIterator(_icu.UBRK_WORD, 'en', 'X')
        it_x.set_text('fooXbar baz')
        self.ae(list(it_x.iter_breaks()), [(0, 3), (4, 3), (8, 3)])
        # count_words and split2 also respect extra break chars
        it_x.set_text('aXbXc')
        self.ae(it_x.count_words(), 3)
        self.ae(it_x.split2(), [(0, 1), (2, 1), (4, 1)])
        # Adjacent extra break chars: empty segments between them are skipped
        it_x.set_text('aXXb')
        self.ae(list(it_x.iter_breaks()), [(0, 1), (3, 1)])
        # Multiple extra break chars
        it_xy = _icu.BreakIterator(_icu.UBRK_WORD, 'en', 'XY')
        it_xy.set_text('aXbYc d')
        self.ae(list(it_xy.iter_breaks()), [(0, 1), (2, 1), (4, 1), (6, 1)])
        # Default (no extra chars) treats "fooXbar" as a single word
        it_default = _icu.BreakIterator(_icu.UBRK_WORD, 'en')
        it_default.set_text('fooXbar')
        self.ae(list(it_default.iter_breaks()), [(0, 7)])
        # None extra_chars is identical to the default
        it_none = _icu.BreakIterator(_icu.UBRK_WORD, 'en', None)
        it_none.set_text('fooXbar')
        self.ae(list(it_none.iter_breaks()), [(0, 7)])
        # Surrogate-pair extra break char: emoji is 2 UTF-16 units but 1 Python codepoint;
        # "hello" is at Python string position 0 (size 5), "world" at position 6 (size 5).
        it_cat = _icu.BreakIterator(_icu.UBRK_WORD, 'en', '\U0001f431')
        it_cat.set_text('hello\U0001f431world')
        self.ae(list(it_cat.iter_breaks()), [(0, 5), (6, 5)])
        # Hyphen as extra break char disables hyphen-joining
        it_hyp = _icu.BreakIterator(_icu.UBRK_WORD, 'en', '-')
        it_hyp.set_text('out-of-the-box')
        self.ae(list(it_hyp.iter_breaks()), [(0, 3), (4, 2), (7, 3), (11, 3)])
        # Without the flag, hyphens join words
        it_no_hyp = _icu.BreakIterator(_icu.UBRK_WORD, 'en')
        it_no_hyp.set_text('out-of-the-box')
        self.ae(list(it_no_hyp.iter_breaks()), [(0, 14)])
        it_comp = _icu.BreakIterator(_icu.UBRK_WORD, 'en', '-.')
        it_comp.set_text('some-thing.else wise')
        self.ae(list(it_comp.iter_breaks()), [(0, 4), (5, 5), (11, 4), (16, 4)])

    def test_word_prefix_find(self) -> None:
        "Test the C implementation of word_prefix_find"
        from calibre_extensions import icu as _icu

        c = icu.primary_collator()
        it = _icu.BreakIterator(_icu.UBRK_WORD, 'en')
        wpf = _icu.word_prefix_find
        # Basic prefix matches
        self.ae(wpf(c, it, 'hello world', 'wo'), 6)
        self.ae(wpf(c, it, 'hello world', 'he'), 0)
        self.ae(wpf(c, it, 'hello world', 'world'), 6)
        self.ae(wpf(c, it, 'hello world', 'hello'), 0)
        self.ae(wpf(c, it, 'masi asim', 'asi'), 5)
        self.ae(wpf(c, it, 'Asimov', 'asi'), 0)
        # No match returns -1
        self.ae(wpf(c, it, 'hello world', 'xyz'), -1)
        # Case-insensitive match with primary collator
        self.ae(wpf(c, it, 'Hello World', 'wo'), 6)
        self.ae(wpf(c, it, 'Hello World', 'he'), 0)
        # Accents ignored with primary collator
        self.ae(wpf(c, it, 'peña mundo', 'pen'), 0)
        # Empty prefix matches first word
        self.ae(wpf(c, it, 'hello world', ''), 0)
        # Empty string returns -1
        self.ae(wpf(c, it, '', 'x'), -1)
        self.ae(wpf(c, it, '', ''), -1)
        # Surrogate pairs: emoji counts as 1 codepoint
        self.ae(wpf(c, it, '\U0001f431 world', 'wo'), 2)
        # Multiple calls reuse the iterator
        self.ae(wpf(c, it, 'one two three', 'tw'), 4)
        self.ae(wpf(c, it, 'one two three', 'th'), 8)

    def test_remove_accents(self) -> None:
        for func in (icu.remove_accents_icu, icu.remove_accents_regex):
            for q, expected in {
                'MännÄr': 'MannAr',
                'Peña': 'Pena',
                'Kátia': 'Katia',
                'Málaga': 'Malaga',
                'François': 'Francois',
                'Phút Hơn': 'Phut Hon',
                '中文': '中文',
            }.items():
                self.ae(expected, func(q))

    def test_split_into_sentences(self) -> None:
        from calibre.spell.break_iterator import split_into_sentences_for_tts

        for sentence, expected in {
            'hello.': [(0, 'hello.')],
            'hello. I love you. Another small sentence. Fini.': [
                (0, 'hello. I love you. Another small sentence.'),
                (43, 'Fini.'),
            ],
            'a very long sentence to be split into at least two smaller sentences': [
                (0, 'a very long sentence to be split into at least two'),
                (51, 'smaller sentences'),
            ],
            'hello\u2029i love you': [(0, 'hello'), (6, 'i love you')],
            'Hi. This is a considerably longer sentence that is well over the minimum length.': [
                (0, 'Hi. This is a considerably longer sentence that is well'),
                (56, 'over the minimum length'),
            ],
        }.items():
            self.ae(expected, list(split_into_sentences_for_tts(sentence, max_sentence_length=40)))


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestICU)


class TestRunner(unittest.main):
    def createTests(self) -> None:  # ty: ignore[incompatible-method-override]
        self.test = find_tests()


def run(verbosity: int = 4) -> None:
    TestRunner(verbosity=verbosity, exit=False)


def test_build() -> None:
    result = TestRunner(verbosity=0, buffer=True, catchbreak=True, failfast=True, argv=sys.argv[:1], exit=False).result
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == '__main__':
    run(verbosity=4)
