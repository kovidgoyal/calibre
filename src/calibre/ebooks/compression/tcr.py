# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

import re
from typing import IO, TYPE_CHECKING

from polyglot.builtins import int_to_byte

if TYPE_CHECKING:
    import unittest


class TCRCompressor:
    '''
    TCR compression takes the form header+code_dict+coded_text.
    The header is always "!!8-Bit!!". The code dict is a list of 256 strings.
    The list takes the form 1 byte length and then a string. Each position in
    The list corresponds to a code found in the file. The coded text is
    string of characters values. for instance the character Q represents the
    value 81 which corresponds to the string in the code list at position 81.
    '''

    def _reset(self) -> None:
        # List of indexes in the codes list that are empty and can hold new codes
        self.unused_codes: set[int] = set()
        self.coded_txt = b''
        # Generate initial codes from text.
        # The index of the list will be the code that represents the characters at that location
        # in the list
        self.codes: list[bytes] = []

    def _combine_codes(self) -> None:
        """
        Combine two codes that always appear in pair into a single code.
        The intent is to create more unused codes.
        """
        possible_codes = []
        a_code = set(re.findall(rb'(?ms).', self.coded_txt))
        # Nothing follows the last code, so it cannot be combined with a following code
        last_code = self.coded_txt[-1:]

        for code in sorted(a_code):
            if code == last_code:
                continue
            single_code = set(re.findall(b'(?ms)%s.' % re.escape(code), self.coded_txt))
            if len(single_code) == 1:
                pair = single_code.pop()
                # A code followed by itself has overlapping pairs, which the
                # search above and the replace below do not handle
                if pair[1:2] != code:
                    possible_codes.append(pair)

        for code in possible_codes:
            # Combining earlier codes can make this one too long
            if self._combined_len(code) > 255:
                continue
            self.coded_txt = self.coded_txt.replace(code, code[0:1])
            self.codes[code[0]] = b'%s%s' % (self.codes[code[0]], self.codes[code[1]])

    def _free_unused_codes(self) -> None:
        """
        Look for codes that do no not appear in the coded text and add them to
        the list of free codes.
        """
        for i in range(256):
            if i not in self.unused_codes:
                if int_to_byte(i) not in self.coded_txt:
                    self.unused_codes.add(i)

    def _combined_len(self, pair: bytes) -> int:
        # The code dictionary stores the length of each code in a single byte
        return len(self.codes[pair[0]]) + len(self.codes[pair[1]])

    def _new_codes(self) -> list[bytes]:
        """
        Create new codes from codes that occur in pairs often.
        """
        possible_new_codes = sorted(set(re.findall(rb'(?ms)..', self.coded_txt)))
        new_codes_count = []

        for c in possible_new_codes:
            count = self.coded_txt.count(c)
            # Less than 3 occurrences will not produce any size reduction.
            if count > 2 and self._combined_len(c) <= 255:
                new_codes_count.append((c, count))

        # Arrange the codes in order of least to most occurring.
        possible_new_codes = [x[0] for x in sorted(new_codes_count, key=lambda c: c[1])]

        return possible_new_codes

    def compress(self, txt: bytes) -> bytes:
        self._reset()

        self.codes = sorted(set(re.findall(rb'(?ms).', txt)))

        # Replace the text with their corresponding code
        # FIXME: python3 is native bytearray, but all we want are bytes
        for c in bytearray(txt):
            self.coded_txt += int_to_byte(self.codes.index(int_to_byte(c)))

        # Zero the unused codes and record which are unused.
        for i in range(len(self.codes), 256):
            self.codes.append(b'')
            self.unused_codes.add(i)

        self._combine_codes()
        possible_codes = self._new_codes()

        while possible_codes and self.unused_codes:
            while possible_codes and self.unused_codes:
                unused_code = self.unused_codes.pop()
                # Take the last possible codes and split it into individual
                # codes. The last possible code is the most often occurring.
                code = possible_codes.pop()
                self.codes[unused_code] = b'%s%s' % (self.codes[ord(code[0:1])], self.codes[ord(code[1:2])])
                self.coded_txt = self.coded_txt.replace(code, int_to_byte(unused_code))
            self._combine_codes()
            self._free_unused_codes()
            possible_codes = self._new_codes()

        self._free_unused_codes()

        # Generate the code dictionary.
        code_dict = []
        for i in range(256):
            if i in self.unused_codes:
                code_dict.append(b'\0')
            else:
                code_dict.append(int_to_byte(len(self.codes[i])) + self.codes[i])

        # Join the identifier with the dictionary and coded text.
        return b'!!8-Bit!!' + b''.join(code_dict) + self.coded_txt


def decompress(stream: IO[bytes]) -> bytes:
    txt = []
    stream.seek(0)
    name = getattr(stream, 'name', None) or repr(stream)
    if stream.read(9) != b'!!8-Bit!!':
        raise ValueError(f'File {name} contains an invalid TCR header.')

    # Codes that the file contents are broken down into.
    entries = []
    for i in range(256):
        entry_len = stream.read(1)
        entry = stream.read(ord(entry_len)) if entry_len else b''
        if not entry_len or len(entry) != ord(entry_len):
            raise ValueError(f'TCR file {name} has a truncated code dictionary.')
        entries.append(entry)

    # Map the values in the file to locations in the string list.
    entry_loc = stream.read(1)
    while entry_loc != b'':  # EOF
        txt.append(entries[ord(entry_loc)])
        entry_loc = stream.read(1)

    return b''.join(txt)


def compress(txt: bytes) -> bytes:
    t = TCRCompressor()
    return t.compress(txt)


def find_tests() -> unittest.TestSuite:
    import io
    import random
    import unittest

    class Test(unittest.TestCase):
        def check(self, data: bytes) -> None:
            self.assertEqual(decompress(io.BytesIO(compress(data))), data, f'data={data[:50]!r} len(data)={len(data)}')

        def test_tcr_compression_round_trip(self) -> None:
            for test in (
                b'',
                b'a',
                b'aaa',  # a code that is followed by itself
                b'aaaaa',
                b'abab',  # the last code has nothing after it
                b'abcabcab',
                b'xy' * 200 + b'x',
                b'Title\n=====\n\nSome text.\n\nSub title\n---------\n\nMore text.\n',
            ):
                self.check(test)
            rnd = random.Random(0)
            for size in range(1, 300, 7):
                self.check(bytes(rnd.choice(b'ab\n') for _ in range(size)))
                self.check(bytes(rnd.randrange(32, 40) for _ in range(size)))

        def test_tcr_compression_long_codes(self) -> None:
            # The code dictionary stores the length of a code in one byte
            self.check(b'=' * 600 + b'\n\nThe end.\n')
            self.check(b'The quick brown fox. ' * 500)

        def test_tcr_decompress_invalid_header(self) -> None:
            with self.assertRaisesRegex(ValueError, 'invalid TCR header'):
                decompress(io.BytesIO(b'not a tcr file'))

        def test_tcr_decompress_truncated(self) -> None:
            data = compress(b'Some text.\n')
            for truncated in (b'!!8-Bit!!', b'!!8-Bit!!\x01', b'!!8-Bit!!\x05ab', data[:100]):
                with self.assertRaisesRegex(ValueError, 'truncated'):
                    decompress(io.BytesIO(truncated))

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
