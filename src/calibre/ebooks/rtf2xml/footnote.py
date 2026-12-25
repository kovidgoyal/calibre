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

from calibre.ebooks.rtf2xml import copy
from calibre.ptempfile import better_mktemp

from . import open_for_read, open_for_write


class Footnote:
    """
    Two public methods are available. The first separates all of the
    footnotes from the body and puts them at the bottom of the text, where
    they are easier to process. The second joins those footnotes to the
    proper places in the body.
    """

    def __init__(
        self,
        in_file: str,
        bug_handler: type[Exception],
        copy: int | None = None,
        run_level: int = 1,
    ) -> None:
        self.__file = in_file
        self.__bug_handler = bug_handler
        self.__copy = copy
        self.__write_to = better_mktemp()
        self.__footnote_holder = ''
        self.__found_a_footnote = 0
        self.__footnote_count = 0

    def __write_foot_marker(self) -> None:
        self.__write_to_foot_obj.write('ob<nu<open-brack<0000\n')
        self.__write_to_foot_obj.write('cw<ci<footnot-mk<nu<true\n')
        self.__write_to_foot_obj.write(f'tx<nu<__________<{self.__footnote_count}\n')
        self.__write_to_foot_obj.write('cb<nu<clos-brack<0000\n')
        self.__write_to_foot_obj.write('tx<nu<__________< \n')
        self.__foot_marker_written = True

    def __first_line_func(self, line: str) -> None:
        """
        Print the tag info for footnotes.  Check whether footnote is an
        endnote and make the tag according to that.
        """
        if self.__token_info == 'cw<nt<type______':
            self.__write_to_foot_obj.write(f'mi<tg<open-att__<footnote<type>endnote<num>{self.__footnote_count}\n')
        else:
            self.__write_to_foot_obj.write(f'mi<tg<open-att__<footnote<num>{self.__footnote_count}\n')
        self.__first_line = 0
        if self.__prepend_marker and not self.__foot_marker_written:
            self.__write_foot_marker()
        self.__prepend_marker = False

    def __close_footnote(self, line: str) -> None:
        if self.__first_line:
            self.__first_line_func(line)
        self.__write_to_foot_obj.write('mi<mk<foot___clo\n')
        self.__write_to_foot_obj.write('mi<tg<close_____<footnote\n')
        self.__write_to_foot_obj.write('mi<mk<footnt-clo\n')

    def __in_footnote_func(self, line: str) -> None:
        """Handle all tokens that are part of footnote"""
        if self.__first_line:
            self.__first_line_func(line)
        if self.__token_info == 'cw<ci<footnot-mk':
            if not self.__foot_marker_written:
                self.__write_foot_marker()
        else:
            self.__write_to_foot_obj.write(line)

    def __found_footnote(self) -> None:
        """Found a footnote"""
        self.__found_a_footnote = 1
        self.__in_footnote = 1
        self.__first_line = 1
        self.__foot_marker_written = False
        self.__prepend_marker = False
        self.__footnote_count += 1
        self.__write_to_foot_obj.write(f'mi<mk<footnt-ope<{self.__footnote_count:04}\n')

    def __default_sep(self, line: str) -> None:
        """Handle all tokens that are not footnote tokens"""
        self.__write_obj.write(line)
        if self.__token_info == 'cw<ci<footnot-mk':
            num = str(self.__footnote_count + 1)
            self.__write_obj.write(f'tx<nu<__________<{num}\n')

    def __initiate_sep_values(self) -> None:
        """
        initiate counters for separate_footnotes method.
        """
        self.__depth = 0
        self.__foot_depth = 0
        self.__in_footnote = 0
        self.__first_line = 0  # have not processed the first line of footnote
        self.__footnote_count = 0
        self.__has_body_marker = 0

    def separate_footnotes(self) -> None:
        """
        Separate all the footnotes in an RTF file and put them at the bottom,
        where they are easier to process.  Each time a footnote is found,
        print all of its contents to a temporary file. Close both the main and
        temporary file. Print the footnotes from the temporary file to the
        bottom of the main file.
        """
        self.__initiate_sep_values()
        self.__footnote_holder = better_mktemp()
        with open_for_read(self.__file) as read_obj:
            with open_for_write(self.__write_to) as self.__write_obj:
                with open_for_write(self.__footnote_holder) as self.__write_to_foot_obj:
                    pending: str | None = None
                    while True:
                        if pending is not None:
                            line = pending
                            pending = None
                        else:
                            line = read_obj.readline()
                        if not line:
                            break
                        self.__token_info = token_info = line[:16]
                        if self.__in_footnote:
                            if token_info == 'cb<nu<clos-brack' and self.__depth == self.__foot_depth:
                                # Closing brace of the group containing the footnote
                                # text. Keep it in the body to pair with the opening
                                # brace already written to the body.
                                self.__depth -= 1
                                self.__in_footnote = 0
                                self.__write_obj.write(line)
                                self.__close_footnote(line)
                            else:
                                if token_info == 'ob<nu<open-brack':
                                    self.__depth += 1
                                elif token_info == 'cb<nu<clos-brack':
                                    self.__depth -= 1
                                self.__in_footnote_func(line)
                        elif token_info == 'cw<nt<footnote__':
                            lookahead = read_obj.readline()
                            self.__found_footnote()
                            if not self.__has_body_marker:
                                self.__write_obj.write('ob<nu<open-brack<0000\n')
                                self.__write_obj.write('cw<ci<footnot-mk<nu<true\n')
                                self.__write_obj.write(f'tx<nu<__________<{self.__footnote_count}\n')
                                self.__write_obj.write('cb<nu<clos-brack<0000\n')
                            self.__write_obj.write(f'mi<mk<footnt-ind<{self.__footnote_count:04}\n')
                            self.__write_obj.write(line)
                            if lookahead and lookahead[:16] == 'ob<nu<open-brack':
                                # \footnote{...}: the group following the control word
                                # holds the footnote text.
                                self.__prepend_marker = True
                                self.__depth += 1
                                self.__foot_depth = self.__depth
                                self.__write_obj.write(lookahead)
                            else:
                                # {\footnote ...}: text runs until the end of the
                                # enclosing group.
                                pending = lookahead
                                self.__foot_depth = self.__depth
                            self.__has_body_marker = 0
                        else:
                            self.__default_sep(line)
                            if token_info == 'ob<nu<open-brack':
                                self.__depth += 1
                            elif token_info == 'cb<nu<clos-brack':
                                self.__depth -= 1
                            if token_info == 'cw<ci<footnot-mk':
                                self.__has_body_marker = 1
                            elif token_info in ('cw<pf<par-end___', 'cw<pf<par-def___'):
                                self.__has_body_marker = 0
        with open_for_read(self.__footnote_holder) as read_obj:
            with open_for_write(self.__write_to, append=True) as write_obj:
                write_obj.write('mi<mk<sect-close\nmi<mk<body-close\nmi<tg<close_____<section\nmi<tg<close_____<body\nmi<tg<close_____<doc\nmi<mk<footnt-beg\n')
                for line in read_obj:
                    write_obj.write(line)
                write_obj.write('mi<mk<footnt-end\n')
        os.remove(self.__footnote_holder)
        copy_obj = copy.Copy(bug_handler=self.__bug_handler)
        if self.__copy:
            copy_obj.copy_file(self.__write_to, 'footnote_separate.data')
        copy_obj.rename(self.__write_to, self.__file)
        os.remove(self.__write_to)

    def update_info(self, file: str, copy: int | None) -> None:
        """
        Unused method
        """
        self.__file = file
        self.__copy = copy

    def __get_foot_body_func(self, line: str) -> None:
        """
        Process lines in main body and look for beginning of footnotes.
        """
        # mi<mk<footnt-end
        if self.__token_info == 'mi<mk<footnt-beg':
            self.__state = 'foot'
        else:
            self.__write_obj.write(line)

    def __get_foot_foot_func(self, line: str) -> None:
        """
        Copy footnotes from bottom of file to a separate, temporary file.
        """
        if self.__token_info == 'mi<mk<footnt-end':
            self.__state = 'body'
        else:
            self.__write_to_foot_obj.write(line)

    def __get_footnotes(self) -> None:
        """
        Private method to remove footnotes from main file.  Read one line from
        the main file at a time. If the state is 'body', call on the private
        __get_foot_foot_func. Otherwise, call on the __get_foot_body_func.
        These two functions do the work of separating the footnotes form the
        body.
        """
        with open_for_read(self.__file) as read_obj:
            with open_for_write(self.__write_to) as self.__write_obj:
                with open_for_write(self.__footnote_holder) as self.__write_to_foot_obj:
                    for line in read_obj:
                        self.__token_info = line[:16]
                        if self.__state == 'body':
                            self.__get_foot_body_func(line)
                        elif self.__state == 'foot':
                            self.__get_foot_foot_func(line)

    def __read_footnote_blocks(self) -> dict[str, str]:
        """
        Read separated footnotes into a mapping of footnote number to tokens,
        so markers can be replaced independently of their order in the file.
        """
        blocks: dict[str, str] = {}
        current_num: str | None = None
        current_lines: list[str] = []
        with open_for_read(self.__footnote_holder) as read_obj:
            for line in read_obj:
                if line.startswith('mi<mk<footnt-ope<'):
                    current_num = line[17:-1]
                    current_lines = []
                elif line == 'mi<mk<footnt-clo\n' and current_num is not None:
                    blocks[current_num] = ''.join(current_lines)
                    current_num = None
                    current_lines = []
                elif current_num is not None:
                    current_lines.append(line)
        return blocks

    def __join_from_temp(self) -> None:
        """
        Private method for rejoining footnotes to body. Read the newly-created
        file that contains the body text but no footnotes. Each time a footnote
        marker is found, insert the matching footnote text in its place.
        """
        blocks = self.__read_footnote_blocks()
        with open_for_read(self.__write_to) as read_obj:
            with open_for_write(self.__write_to2) as self.__write_obj:
                for line in read_obj:
                    if line[:16] == 'mi<mk<footnt-ind':
                        foot = blocks.get(line[17:-1])
                        if foot is not None:
                            self.__write_obj.write(foot)
                    else:
                        self.__write_obj.write(line)

    def join_footnotes(self) -> None:
        """
        Join the footnotes from the bottom of the file and put them in their
        former places.  First, remove the footnotes from the bottom of the
        input file, outputting them to a temporary file. This creates two new
        files, one without footnotes, and one of just footnotes. Then replace
        each footnote marker in the body with its footnote.
        """
        if not self.__found_a_footnote:
            return
        self.__write_to2 = better_mktemp()
        self.__state = 'body'
        self.__get_footnotes()
        self.__join_from_temp()
        copy_obj = copy.Copy(bug_handler=self.__bug_handler)
        if self.__copy:
            copy_obj.copy_file(self.__write_to2, 'footnote_joined.data')
        copy_obj.rename(self.__write_to2, self.__file)
        os.remove(self.__write_to2)
        os.remove(self.__footnote_holder)
