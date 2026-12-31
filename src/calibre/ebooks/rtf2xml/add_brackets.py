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
#                                                                       #
#########################################################################
import os
import sys

from calibre.ebooks.rtf2xml import check_brackets, copy
from calibre.ptempfile import better_mktemp

from . import open_for_read, open_for_write


class AddBrackets:
    """
    Add brackets for old RTF.
    Logic:
    When control words without their own brackets are encountered
    and in the list of allowed words, this will add brackets
    to facilitate the treatment of the file
    """

    def __init__(
        self,
        in_file: str,
        bug_handler: type[Exception],
        copy: int | None = None,
        run_level: int = 1,
    ) -> None:
        """
        Required:
            'file'--file to parse
        Optional:
            'copy'-- whether to make a copy of result for debugging
            'temp_dir' --where to output temporary results (default is
            directory from which the script is run.)
        Returns:
            nothing
        """
        self.__file = in_file
        self.__bug_handler = bug_handler
        self.__copy = copy
        self.__write_to = better_mktemp()
        self.__run_level = run_level
        self.__state_dict = {
            'before_body': self.__before_body_func,
            'in_body': self.__in_body_func,
            'after_control_word': self.__after_control_word_func,
            'in_ignore': self.__ignore_func,
        }
        self.__accept = [
            'cw<ci<bold______',
            'cw<ci<annotation',
            'cw<ci<blue______',
            # 'cw<ci<bold______',
            'cw<ci<caps______',
            'cw<ci<char-style',
            'cw<ci<dbl-strike',
            'cw<ci<emboss____',
            'cw<ci<engrave___',
            'cw<ci<font-color',
            'cw<ci<font-down_',
            'cw<ci<font-size_',
            'cw<ci<font-style',
            'cw<ci<font-up___',
            'cw<ci<footnot-mk',
            'cw<ci<green_____',
            'cw<ci<hidden____',
            'cw<ci<italics___',
            'cw<ci<outline___',
            'cw<ci<red_______',
            'cw<ci<shadow____',
            'cw<ci<small-caps',
            'cw<ci<strike-thr',
            'cw<ci<subscript_',
            'cw<ci<superscrip',
            'cw<ci<underlined',
            # 'cw<ul<underlined',
        ]
        # Only one of these is in effect at a time
        self.__scripts = ('cw<ci<font-down_', 'cw<ci<font-up___', 'cw<ci<subscript_', 'cw<ci<superscrip')

    def __initiate_values(self) -> None:
        """
        Init temp values
        """
        self.__state = 'before_body'
        self.__inline = {}
        self.__temp_group = []
        self.__open_bracket = False
        self.__existing_group = []
        self.__found_brackets = False

    def __before_body_func(self, line: str) -> None:
        """
        If we are before the body, not interest in changing anything
        """
        if self.__token_info == 'mi<mk<body-open_':
            self.__state = 'in_body'
        self.__write_obj.write(line)

    def __in_body_func(self, line: str) -> None:
        """
        Select what action to take in body:
            1-At the end of the file close the bracket if a bracket was opened
            This happens if there is achange
            2-If an open bracket is found the code inside is ignore
            (written without modifications)
            3-If an accepted control word is found put the line
            in a buffer then change state to after cw
            4-Else simply write the line
        """
        if line == 'cb<nu<clos-brack<0001\n' or self.__token_info in {'mi<mk<footnt-clo', 'mi<mk<head___clo'}:
            # The end of the body, a footnote, a header or a footer
            self.__inline = {}
            self.__write_group()
            self.__write_obj.write(line)
        elif self.__token_info == 'ob<nu<open-brack':
            self.__found_brackets = True
            self.__state = 'in_ignore'
            self.__ignore_count = self.__ob_count
            self.__existing_group = [line]
        elif self.__token_info in self.__accept or self.__token_info == 'cw<ci<plain_____':
            self.__state = 'after_control_word'
            self.__after_control_word_func(line)
        else:
            self.__write_obj.write(line)

    def __after_control_word_func(self, line: str) -> None:
        """
        After a cw either add next allowed cw to temporary list or
        change group and write it.
        If the token leading to an exit is an open bracket go to
        ignore otherwise goto in body
        """
        if self.__token_info in self.__accept:
            self.__temp_group.append(line)
        elif self.__token_info == 'cw<ci<plain_____':
            # Reset all formatting
            self.__inline = {}
            self.__temp_group = []
            self.__write_obj.write(line)
        elif self.__token_info != 'cw<pf<par-end___' and (
            line.startswith(('cw<pf', 'cw<ss', 'cw<ls', 'cw<bd<bor-par')) or self.__token_info == 'cw<tb<in-table__'
        ):
            # A bracket would end the definition of the paragraph
            self.__write_obj.write(line)
        else:
            self.__change_permanent_group()
            self.__write_group()
            self.__state = 'in_body'
            self.__in_body_func(line)

    def __write_group(self) -> None:
        """
        Write a temporary group after accepted control words end
        But this is mostly useless in my opinion as there is no list of rejected cw
        This may be a way to implement future old rtf processing for cw
        Utility: open a group to just put brackets but why be so complicated?
        Scheme: open brackets, write cw then go to body and back with cw after
        """
        if self.__open_bracket:
            self.__write_obj.write('cb<nu<clos-brack<0003\n')
            self.__open_bracket = False

        # Black is the default, setting it would make text unreadable on dark pages
        inline_string = ''.join([f'{k}<nu<{v}\n' for k, v in self.__inline.items() if v not in {'false', '0.00', '#000000'}])
        if inline_string:
            self.__write_obj.write(f'ob<nu<open-brack<0003\n{inline_string}')
            self.__open_bracket = True
        self.__temp_group = []

    def __change_permanent_group(self) -> None:
        """
        Use temp group to change permanent group
        Formatting stays in effect until it is changed or reset
        """
        # these are not formatting, but mark a single place
        for name in ('cw<ci<annotation', 'cw<ci<footnot-mk'):
            self.__inline.pop(name, None)
        for line in self.__temp_group:
            name = line[:16]
            if name in self.__scripts:
                for x in self.__scripts:
                    self.__inline.pop(x, None)
            self.__inline[name] = line[20:-1]

    def __ignore_func(self, line: str) -> None:
        """
        Just copy data inside of RTF brackets already here. If all the text
        in them comes after \\plain, it must not get the current formatting.
        """
        self.__existing_group.append(line)
        if self.__token_info == 'cb<nu<clos-brack' and self.__cb_count == self.__ignore_count:
            self.__state = 'in_body'
            if self.__open_bracket and self.__is_plain_group():
                self.__write_obj.write('cb<nu<clos-brack<0003\n')
                self.__open_bracket = False
                # Opens it again
                self.__state = 'after_control_word'
            self.__write_obj.write(''.join(self.__existing_group))

    def __is_plain_group(self) -> bool:
        """
        Return True if all text in the existing group comes after \\plain and
        there is nothing else in it, such as the marker of a list item
        """
        # For every open bracket, if the formatting was reset
        plain: list[bool] = [False]
        for line in self.__existing_group:
            if line.startswith('ob<nu<open-brack'):
                plain.append(plain[-1])
            elif line.startswith('cb<nu<clos-brack'):
                plain.pop()
            elif line.startswith('cw<ci<plain_____'):
                plain[-1] = True
            elif not line.startswith(('cw<ci<', 'tx<', 'cw<pf<par-end___')) or (line.startswith('tx<') and not plain[-1]):
                return False
        return True

    def __check_brackets(self, in_file: str) -> bool:
        """
        Return True if brackets match
        """
        check_brack_obj = check_brackets.CheckBrackets(file=in_file)
        return check_brack_obj.check_brackets()[0]

    def add_brackets(self) -> None:
        self.__initiate_values()
        with open_for_read(self.__file) as read_obj:
            with open_for_write(self.__write_to) as self.__write_obj:
                for line in read_obj:
                    self.__token_info = line[:16]
                    if self.__token_info == 'ob<nu<open-brack':
                        self.__ob_count = line[-5:-1]
                    if self.__token_info == 'cb<nu<clos-brack':
                        self.__cb_count = line[-5:-1]
                    action = self.__state_dict.get(self.__state)
                    if action is None:
                        sys.stderr.write(f'No matching state in module add_brackets.py\n{self.__state}\n')
                    else:
                        action(line)
        # Check bad brackets
        if self.__check_brackets(self.__write_to):
            copy_obj = copy.Copy(bug_handler=self.__bug_handler)
            if self.__copy:
                copy_obj.copy_file(self.__write_to, 'add_brackets.data')
            copy_obj.rename(self.__write_to, self.__file)
        elif self.__run_level > 0:
            sys.stderr.write('Sorry, but this files has a mix of old and new RTF.\nSome characteristics cannot be converted.\n')
        os.remove(self.__write_to)
