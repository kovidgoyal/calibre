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

OPEN_BRACKET = 'ob<nu<open-brack'
CLOSE_BRACKET = 'cb<nu<clos-brack'
ENDNOTE = 'cw<nt<type______'
MARKER = 'cw<ci<footnot-mk'
# control words that only change how the following characters look
CHARACTER_FORMATTING = ('cw<ci<', 'cw<ss<char-style', 'cw<pf<language__')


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
        self.__found_a_footnote = 0

    def __marker_group(self, num: int) -> list[str]:
        """
        A footnote reference marker, in its own group so that its style does not
        apply to the surrounding text.
        """
        return [
            f'{OPEN_BRACKET}<0000\n',
            f'{MARKER}<nu<true\n',
            f'tx<nu<__________<{num}\n',
            f'{CLOSE_BRACKET}<0000\n',
        ]

    def __found_footnote(self, line: str, starts_group: bool) -> None:
        """
        Found a footnote. There are two forms: {\footnote text}, where the text
        runs to the end of the group that the control word starts, possibly
        after some character formatting, and \footnote{text}, where the text is
        the group that follows it.
        """
        self.__found_a_footnote = 1
        self.__footnote_count += 1
        self.__note = []
        self.__foot_depth = self.__depth
        self.__bare_form = False
        self.__footnote_line = line
        # the form is only known once the token after the control word is seen
        self.__awaiting_group = not starts_group
        if starts_group:
            self.__write_footnote_reference()

    def __write_footnote_reference(self) -> None:
        """Mark the place in the body where the footnote belongs"""
        # \footnote{text} has no reference in the body, unless the source
        # provides one with \chftn
        if self.__bare_form and not self.__has_body_marker:
            self.__write_obj.writelines(self.__marker_group(self.__footnote_count))
        self.__write_obj.write(f'mi<mk<footnt-ind<{self.__footnote_count:04}\n')
        self.__write_obj.write(self.__footnote_line)
        self.__has_body_marker = False

    def __in_footnote_func(self, line: str, note: list[str]) -> None:
        """Handle all tokens that are part of footnote"""
        token_info = line[:16]
        if self.__awaiting_group and token_info != ENDNOTE:
            self.__awaiting_group = False
            self.__bare_form = token_info == OPEN_BRACKET
            self.__write_footnote_reference()
            if self.__bare_form:
                # the braces of the group stay in the body and are also copied to
                # the footnote, so that its formatting applies to its text
                self.__depth += 1
                self.__foot_depth = self.__depth
                self.__write_obj.write(line)
                note.append(line)
                return
        if token_info == CLOSE_BRACKET:
            if self.__depth == self.__foot_depth:
                # the end of the group containing the footnote, its opening
                # brace is in the body
                self.__depth -= 1
                self.__write_obj.write(line)
                if self.__bare_form:
                    note.append(line)
                self.__close_footnote(note)
                return
            self.__depth -= 1
        elif token_info == OPEN_BRACKET:
            self.__depth += 1
        if token_info == MARKER:
            if self.__bare_form and self.__depth == self.__foot_depth:
                # there is no group in the footnote to limit the style of the marker
                note.extend(self.__marker_group(self.__footnote_count))
            else:
                note += [line, f'tx<nu<__________<{self.__footnote_count}\n']
        else:
            note.append(line)

    def __close_footnote(self, note: list[str]) -> None:
        """
        Print the footnote, with its tags, to the temporary file. Check whether
        footnote is an endnote and make the tag according to that.
        """
        is_endnote = any(x.startswith(ENDNOTE) for x in note)
        endnote = '<type>endnote' if is_endnote else ''
        if self.__bare_form and not any(x.startswith(MARKER) for x in note):
            note = self.__marker_group(self.__footnote_count) + ['tx<nu<__________< \n'] + note
        self.__write_to_foot_obj.write(f'mi<mk<footnt-ope<{self.__footnote_count:04}\n')
        self.__write_to_foot_obj.write(f'mi<tg<open-att__<footnote{endnote}<num>{self.__footnote_count}\n')
        self.__write_to_foot_obj.writelines(note)
        self.__write_to_foot_obj.write('mi<mk<foot___clo\n')
        self.__write_to_foot_obj.write('mi<tg<close_____<footnote\n')
        self.__write_to_foot_obj.write('mi<mk<footnt-clo\n')
        self.__note = None

    def __default_sep(self, line: str, starts_group: bool) -> None:
        """Handle all tokens that are not footnote tokens"""
        token_info = line[:16]
        if token_info == 'cw<nt<footnote__':
            self.__found_footnote(line, starts_group)
            return
        self.__write_obj.write(line)
        if token_info == OPEN_BRACKET:
            self.__depth += 1
        elif token_info == CLOSE_BRACKET:
            self.__depth -= 1
        elif token_info == MARKER:
            self.__has_body_marker = True
            self.__write_obj.write(f'tx<nu<__________<{self.__footnote_count + 1}\n')
        elif line.startswith('tx<') and line[17:].strip():
            # a marker followed by text does not belong to a later footnote
            self.__has_body_marker = False

    def __initiate_sep_values(self) -> None:
        """
        initiate counters for separate_footnotes method.
        """
        self.__depth = 0
        self.__foot_depth = 0
        self.__footnote_count = 0
        # the tokens of the footnote being read, None when in the body
        self.__note: list[str] | None = None
        self.__footnote_line = ''
        self.__awaiting_group = False
        self.__bare_form = False
        self.__has_body_marker = False

    def separate_footnotes(self) -> None:
        """
        Separate all the footnotes in an RTF file and put them at the bottom,
        where they are easier to process.  Each time a footnote is found,
        collect all of its contents and print them to a temporary file. Close
        both the main and temporary file. Print the footnotes from the temporary
        file to the bottom of the main file.
        """
        self.__initiate_sep_values()
        self.__footnote_holder = better_mktemp()
        with open_for_read(self.__file) as read_obj:
            with open_for_write(self.__write_to) as self.__write_obj:
                with open_for_write(self.__footnote_holder) as self.__write_to_foot_obj:
                    # True while only character formatting has followed the
                    # last opening brace
                    starts_group = False
                    for line in read_obj:
                        if self.__note is None:
                            self.__default_sep(line, starts_group)
                        else:
                            self.__in_footnote_func(line, self.__note)
                        if line.startswith(OPEN_BRACKET):
                            starts_group = True
                        elif not (line.startswith(CHARACTER_FORMATTING) or (line.startswith('tx<') and not line[17:].strip())):
                            starts_group = False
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

    def __get_foot_from_temp(self, num: str) -> str | None:
        """
        Private method for joining footnotes to body. This method reads from
        the temporary file until the proper footnote marker is found. It
        collects all the tokens until the end of the footnote, and returns
        them as a string.
        """
        look_for = 'mi<mk<footnt-ope<' + num + '\n'
        found_foot = 0
        string_to_return = ''
        for line in self.__read_from_foot_obj:
            if found_foot:
                if line == 'mi<mk<footnt-clo\n':
                    return string_to_return
                string_to_return = string_to_return + line
            elif line == look_for:
                found_foot = 1

    def __join_from_temp(self) -> None:
        """
        Private method for rejoining footnotes to body.  Read from the
        newly-created, temporary file that contains the body text but no
        footnotes. Each time a footnote marker is found, call the private
        method __get_foot_from_temp(). This method will return a string to
        print out to the third file.
        If no footnote marker is found, simply print out the token (line).
        """
        with open_for_read(self.__footnote_holder) as self.__read_from_foot_obj:
            with open_for_read(self.__write_to) as read_obj:
                with open_for_write(self.__write_to2) as self.__write_obj:
                    for line in read_obj:
                        if line[:16] == 'mi<mk<footnt-ind':
                            foot = self.__get_foot_from_temp(line[17:-1])
                            # separate_footnotes() wrote a footnote for every marker
                            assert foot is not None
                            line = foot
                        self.__write_obj.write(line)

    def join_footnotes(self) -> None:
        """
        Join the footnotes from the bottom of the file and put them in their
        former places.  First, remove the footnotes from the bottom of the
        input file, outputting them to a temporary file. This creates two new
        files, one without footnotes, and one of just footnotes. Open both
        these files to read. When a marker is found in the main file, find the
        corresponding marker in the footnote file. Output the mix of body and
        footnotes to a third file.
        """
        if not self.__found_a_footnote:
            return
        self.__write_to2 = better_mktemp()
        self.__state = 'body'
        self.__get_footnotes()
        self.__join_from_temp()
        # self.__write_obj.close()
        # self.__read_from_foot_obj.close()
        copy_obj = copy.Copy(bug_handler=self.__bug_handler)
        if self.__copy:
            copy_obj.copy_file(self.__write_to2, 'footnote_joined.data')
        copy_obj.rename(self.__write_to2, self.__file)
        os.remove(self.__write_to2)
        os.remove(self.__footnote_holder)
