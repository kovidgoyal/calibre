#########################################################################
#                                                                       #
#                                                                       #
#   copyright 2002 Paul Henry Tremblay                                  #
#                                                                       #
#   This program is distributed in the hope that it will be useful,     #
#   but WITHOUT ANY WARRANTY; without even the implied warranty of      #
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU    #
#   General Public License for more details.                            #
#                                                                       #
#                                                                       #
#########################################################################
import os
import re

from calibre.ebooks.rtf2xml import copy
from calibre.ebooks.rtf2xml.default_encoding import lead_bytes
from calibre.ptempfile import better_mktemp
from calibre.utils.cleantext import clean_ascii_chars

CODE_PAGE_PAT = re.compile(rb'\\ansicpg(\d+)')
# An escaped backslash, binary data or a run of bytes above 0x7f
RAW_BYTES_PAT = re.compile(rb'\\\\|\\bin(\d+) ?|[\x80-\xff]+')


def escape_raw_bytes(data: bytes, lead: frozenset[int]) -> bytes:
    """
    Characters above 0x7f should be written as hex escapes, but some writers
    put raw bytes in the code page of the document into the file. Escape them
    so that they are decoded with that code page. Runs of bytes that are valid
    UTF-8 are left alone, as some writers use raw UTF-8. lead is the set of
    bytes that start a multibyte character in the code page of the document,
    the byte after them is part of the character even when it is below 0x80,
    so it is escaped too, as it can be a backslash or a brace.
    """
    ans = []
    pos = 0
    while (m := RAW_BYTES_PAT.search(data, pos)) is not None:
        start, end = m.span()
        ans.append(data[pos:start])
        if m.group(1) is not None:
            # \binN is followed by N bytes of binary data, copy them unchanged
            end = min(len(data), end + int(m.group(1)))
            ans.append(data[start:end])
        elif data[start] < 0x80:
            ans.append(m.group())  # escaped backslash
        else:
            try:
                m.group().decode('utf-8')
            except UnicodeDecodeError:
                if lead:
                    end = start
                    while end < len(data) and data[end] > 0x7F:
                        end += 2 if data[end] in lead else 1
                    end = min(end, len(data))
                ans.append(b''.join(b"\\'%02x" % b for b in data[start:end]))
            else:
                ans.append(m.group())
        pos = end
    ans.append(data[pos:])
    return b''.join(ans)


class FixLineEndings:
    """Fix line endings"""

    def __init__(
        self,
        bug_handler: type[Exception],
        in_file: str | None = None,
        copy: int | None = None,
        run_level: int = 1,
        replace_illegals: int = 1,
        default_code_page: str = '1252',
    ) -> None:
        self.__file = in_file
        self.__bug_handler = bug_handler
        self.__copy = copy
        self.__run_level = run_level
        self.__write_to = better_mktemp()
        self.__replace_illegals = replace_illegals
        self.__default_code_page = default_code_page

    def fix_endings(self) -> None:
        # read
        assert self.__file is not None
        with open(self.__file, 'rb') as read_obj:
            input_file = read_obj.read()
        # calibre go from win and mac to unix
        input_file = input_file.replace(b'\r\n', b'\n')
        input_file = input_file.replace(b'\r', b'\n')
        if not input_file.isascii():
            m = CODE_PAGE_PAT.search(input_file)
            code_page = m.group(1).decode('ascii') if m is not None and int(m.group(1)) else self.__default_code_page
            input_file = escape_raw_bytes(input_file, lead_bytes(code_page))
        # remove ASCII invalid chars : 0 to 8 and 11-14 to 24-26-27
        if self.__replace_illegals:
            input_file = clean_ascii_chars(input_file)
        # write
        with open(self.__write_to, 'wb') as write_obj:
            write_obj.write(input_file)
        # copy
        copy_obj = copy.Copy(bug_handler=self.__bug_handler)
        if self.__copy:
            copy_obj.copy_file(self.__write_to, 'line_endings.data')
        copy_obj.rename(self.__write_to, self.__file)
        os.remove(self.__write_to)
