#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Support for ignoring differences in whitespace when diffing. Lines are matched
using whitespace normalized keys and changes that consist only of whitespace,
such as text re-flowed onto a different number of lines, are marked with the
special ``whitespace`` tag so that they can be displayed as unchanged.
"""

import re
import unittest
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

type OpcodeTag = Literal['equal', 'replace', 'insert', 'delete', 'whitespace']
type Opcode = tuple[OpcodeTag, int, int, int, int]

UNCHANGED_TAGS = frozenset(('equal', 'whitespace'))
# Only these characters are whitespace in HTML, other space characters such
# as non-breaking spaces are significant
HTML_WHITESPACE = ' \t\n\r\f'
html_whitespace = re.compile(f'[{HTML_WHITESPACE}]+')


def normalize_whitespace(text: str) -> str:
    "Collapse runs of whitespace to a single space and remove leading and trailing whitespace"
    return html_whitespace.sub(' ', text).strip(' ')


def is_whitespace(text: str) -> bool:
    return bool(text) and not text.strip(HTML_WHITESPACE)


def is_whitespace_only_change(left: Sequence[str], right: Sequence[str]) -> bool:
    "Return True if the specified blocks of lines differ only in whitespace, including line breaks"
    return normalize_whitespace(' '.join(left)) == normalize_whitespace(' '.join(right))


def mark_whitespace_changes(opcodes: Iterable[tuple[str, int, int, int, int]], left: Sequence[str], right: Sequence[str]) -> list[Opcode]:
    ans: list[Opcode] = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag not in ('equal', 'replace', 'insert', 'delete'):
            raise ValueError(f'Unknown opcode tag: {tag}')
        ans.append(('whitespace' if tag != 'equal' and is_whitespace_only_change(left[i1:i2], right[j1:j2]) else tag, i1, i2, j1, j2))
    return ans


def _is_long_equal(code: Opcode, threshold: int) -> bool:
    return code[0] == 'equal' and code[2] - code[1] > threshold


def _head(code: Opcode, n: int) -> list[Opcode]:
    tag, i1, i2, j1, j2 = code
    return [(tag, i1, min(i2, i1 + n), j1, min(j2, j1 + n))] if n > 0 else []


def _tail(code: Opcode, n: int) -> list[Opcode]:
    tag, i1, i2, j1, j2 = code
    return [(tag, max(i1, i2 - n), i2, max(j1, j2 - n), j2)] if n > 0 else []


def group_opcodes(codes: Sequence[Opcode], n: int = 3) -> list[list[Opcode]]:
    """Like SequenceMatcher.get_grouped_opcodes() except that whitespace
    changes are treated as unchanged, so they do not cause groups to be
    created, while still being present in the groups they fall in. Only equal
    blocks are trimmed to n lines of context, since whitespace blocks can have
    different lengths on the two sides."""
    changed = [i for i, code in enumerate(codes) if code[0] not in UNCHANGED_TAGS]
    if not changed:
        return []
    groups: list[list[Opcode]] = []
    leading = codes[: changed[0]]
    last_long = max((i for i, code in enumerate(leading) if _is_long_equal(code, n)), default=None)
    group = list(leading) if last_long is None else [*_tail(leading[last_long], n), *leading[last_long + 1 :]]
    for k, idx in enumerate(changed):
        group.append(codes[idx])
        if k + 1 < len(changed):
            run = codes[idx + 1 : changed[k + 1]]
            long_ones = [i for i, code in enumerate(run) if _is_long_equal(code, 2 * n)]
            if long_ones:
                first, last = long_ones[0], long_ones[-1]
                group.extend(run[:first])
                group.extend(_head(run[first], n))
                groups.append(group)
                group = [*_tail(run[last], n), *run[last + 1 :]]
            else:
                group.extend(run)
        else:
            trailing = codes[idx + 1 :]
            first_long = next((i for i, code in enumerate(trailing) if _is_long_equal(code, n)), None)
            if first_long is None:
                group.extend(trailing)
            else:
                group.extend(trailing[:first_long])
                group.extend(_head(trailing[first_long], n))
            groups.append(group)
    return groups


class WhitespaceDiffTest(unittest.TestCase):
    def test_normalize_whitespace(self) -> None:
        self.assertEqual(normalize_whitespace('  <p>a \t b</p>\r\n'), '<p>a b</p>')
        # Non-breaking spaces are significant in HTML
        self.assertEqual(normalize_whitespace('a\xa0 b'), 'a\xa0 b')
        self.assertTrue(is_whitespace(' \t'))
        self.assertFalse(is_whitespace(''))
        self.assertFalse(is_whitespace('\xa0'))

    def test_whitespace_only_change(self) -> None:
        self.assertTrue(is_whitespace_only_change(['<p>one two', '  three</p>'], ['<p>one', 'two three</p>']))
        self.assertTrue(is_whitespace_only_change(['', '  '], []))
        self.assertFalse(is_whitespace_only_change(['<p>one two</p>'], ['<p>onetwo</p>']))

    def test_matching(self) -> None:
        from calibre.gui2.tweak_book.diff import get_sequence_matcher

        left = ['<body>', '  <p>one two', '  three</p>', '<hr/>', '<p>four</p>', '</body>']
        right = ['<body>', '<p>one', 'two three</p>', '\t<hr/>', '', '<p>FOUR</p>', '</body>']
        lk, rk = [normalize_whitespace(x) for x in left], [normalize_whitespace(x) for x in right]
        codes = mark_whitespace_changes(get_sequence_matcher()(None, lk, rk).get_opcodes(), lk, rk)
        self.assertEqual([c[0] for c in codes], ['equal', 'whitespace', 'equal', 'replace', 'equal'])
        self.assertRaises(ValueError, mark_whitespace_changes, [('bad', 0, 0, 0, 0)], lk, rk)

    def test_group_opcodes(self) -> None:
        self.assertEqual(group_opcodes([('equal', 0, 10, 0, 10), ('whitespace', 10, 12, 10, 11), ('equal', 12, 20, 11, 19)]), [])
        codes: list[Opcode] = [
            ('equal', 0, 10, 0, 10),
            ('replace', 10, 11, 10, 11),
            ('equal', 11, 13, 11, 13),
            ('whitespace', 13, 15, 13, 14),
            ('equal', 15, 30, 14, 29),
            ('insert', 30, 30, 29, 30),
            ('whitespace', 30, 31, 30, 32),
            ('equal', 31, 40, 32, 41),
        ]
        self.assertEqual(
            group_opcodes(codes, 3),
            [
                [('equal', 7, 10, 7, 10), ('replace', 10, 11, 10, 11), ('equal', 11, 13, 11, 13), ('whitespace', 13, 15, 13, 14), ('equal', 15, 18, 14, 17)],
                [('equal', 27, 30, 26, 29), ('insert', 30, 30, 29, 30), ('whitespace', 30, 31, 30, 32), ('equal', 31, 34, 32, 35)],
            ],
        )
        # A short equal block between changes does not split the group
        self.assertEqual(len(group_opcodes(codes, 10)), 1)
        # Whitespace changes at the edges are kept
        self.assertEqual(
            group_opcodes([('whitespace', 0, 1, 0, 2), ('delete', 1, 2, 2, 2)], 3),
            [[('whitespace', 0, 1, 0, 2), ('delete', 1, 2, 2, 2)]],
        )


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(WhitespaceDiffTest)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_cli

    run_cli(find_tests())
