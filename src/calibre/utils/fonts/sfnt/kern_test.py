#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import unittest
from struct import calcsize, pack, unpack_from

from calibre.utils.fonts.sfnt.kern import KernTable

type Pairs = dict[tuple[int, int], int]


def kern_table(version: int, *subtables: Pairs) -> bytes:
    "Create a kern table with one format 0 subtable for every set of pairs"
    ans = pack('>HH', 0, len(subtables)) if version == 0 else pack('>LL', 0x10000, len(subtables))
    for pairs in subtables:
        body = pack('>4H', len(pairs), 0, 0, 0) + b''.join(pack('>2Hh', *k, v) for k, v in pairs.items())
        if version == 0:
            ans += pack('>3H', 0, 6 + len(body), 1) + body
        else:
            ans += pack('>L2H', 8 + len(body), 0, 0) + body
    return ans


def read_kern_table(raw: bytes) -> list[Pairs]:
    header, subtable_header = ('>HH', '>3H') if raw[:2] == b'\0\0' else ('>LL', '>L2H')
    num_tables = unpack_from(header, raw)[1]
    offset = calcsize(header)
    ans = []
    for _ in range(num_tables):
        offset += calcsize(subtable_header)
        num_pairs = unpack_from('>H', raw, offset)[0]
        offset += 8
        pairs = {}
        for _ in range(num_pairs):
            left, right, value = unpack_from('>2Hh', raw, offset)
            pairs[left, right] = value
            offset += 6
        ans.append(pairs)
    return ans


class TestKernTable(unittest.TestCase):
    def test_kern_restrict_to_glyphs(self) -> None:
        first, second, third = {(1, 2): -10, (1, 3): 5}, {(4, 5): -20, (4, 6): 7}, {(7, 8): -30, (7, 9): 9}
        for version in (0, 1):
            for glyphs, expected in (
                ({1, 2, 3, 4, 5, 6, 7, 8, 9}, [first, second, third]),
                ({1, 2, 4, 5, 7, 8}, [{(1, 2): -10}, {(4, 5): -20}, {(7, 8): -30}]),
                # Subtables after one that has no pairs left must be kept
                ({4, 5, 7, 8}, [{(4, 5): -20}, {(7, 8): -30}]),
                ({1, 2, 7, 8}, [{(1, 2): -10}, {(7, 8): -30}]),
                ({7, 8}, [{(7, 8): -30}]),
                ({1, 4, 7}, []),
            ):
                with self.subTest(version=version, glyphs=glyphs):
                    table = KernTable(kern_table(version, first, second, third))
                    table.restrict_to_glyphs(glyphs)
                    self.assertEqual(read_kern_table(table()), expected)

    def test_kern_other_formats_are_preserved(self) -> None:
        # The format is in the high byte of coverage for version 0 and the low byte for version 1
        for version, header, subtable in (
            (0, pack('>HH', 0, 2), pack('>3H', 0, 20, 0x0201) + bytes(14)),
            (1, pack('>LL', 0x10000, 2), pack('>L2H', 22, 2, 0) + bytes(14)),
        ):
            with self.subTest(version=version):
                # Append a format 0 subtable, which must still be restricted
                format_0 = kern_table(version, {(1, 2): -10})[len(header) :]
                table = KernTable(header + subtable + format_0)
                table.restrict_to_glyphs({7, 8})
                self.assertEqual(table(), pack('>HH' if version == 0 else '>LL', version << 16, 1) + subtable)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestKernTable)
