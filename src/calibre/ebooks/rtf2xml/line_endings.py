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
from calibre.ptempfile import better_mktemp
from calibre.utils.cleantext import clean_ascii_chars


class FixLineEndings:
    """Fix line endings"""

    def __init__(
        self,
        bug_handler: type[Exception],
        in_file: str | None = None,
        copy: int | None = None,
        run_level: int = 1,
        replace_illegals: int = 1,
    ) -> None:
        self.__file = in_file
        self.__bug_handler = bug_handler
        self.__copy = copy
        self.__run_level = run_level
        self.__write_to = better_mktemp()
        self.__replace_illegals = replace_illegals

    def fix_endings(self) -> None:
        # read
        assert self.__file is not None
        with open(self.__file, 'rb') as read_obj:
            input_file = read_obj.read()
        # calibre go from win and mac to unix
        input_file = input_file.replace(b'\r\n', b'\n')
        input_file = input_file.replace(b'\r', b'\n')
        # Characters above 0x7f should be written as hex escapes, but some
        # writers put raw bytes in the code page of the document into the
        # file. Escape them so that they are decoded with that code page.
        # Files that are mostly valid UTF-8 are left alone as some writers
        # use raw UTF-8.
        text = input_file.decode('utf-8', 'replace')
        invalid = text.count('\ufffd') - input_file.count(b'\xef\xbf\xbd')
        if invalid and invalid > len(re.findall(r'[^\x00-\x7f]', text)) - invalid:
            input_file = re.sub(rb'[\x80-\xff]', lambda m: b"\\'%02x" % ord(m.group()), input_file)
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
