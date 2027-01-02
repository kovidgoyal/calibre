import os
import re
import sys
from dataclasses import dataclass, field

from calibre.ebooks.rtf2xml import copy
from calibre.ptempfile import better_mktemp

from . import open_for_read, open_for_write

'''
States.
1. default
    1. an open bracket ends this state.
    2. Text print out text. Print out any groups_in_waiting.
    3. closed bracket. Close groups
2. after an open bracket
    1. The lack of a control word ends this state.
    2. paragraph end -- close out all tags
    3. footnote beg -- close out all tags
'''

# The formatting that text in a group inherits from the text around the group in
# the output, with its default values, which \plain resets it to
INHERITED_FORMATTING = {
    'bold': 'false',
    'italics': 'false',
    'small-caps': 'false',
    'font-size': '12.00',
    'font-color': '#000000',
}
# What \plain does not remove from a group, and paragraph definitions do not replace
NOT_RESET_BY_PLAIN = frozenset({'annotation', 'caps', 'character-style', 'font-style', 'footnote-marker'})

# What applies to a whole group, not only to the text after it
OF_WHOLE_GROUP = frozenset({'annotation', 'character-style', 'footnote-marker'})


def inherited_formatting(attrs: dict[str, str]) -> dict[str, str]:
    """Return the inherited formatting in attrs, without what has its default value"""
    return {k: v for k, v in attrs.items() if k in INHERITED_FORMATTING and v not in {'false', '0', INHERITED_FORMATTING[k]}}


@dataclass
class Group:
    """A group and its formatting"""

    attrs: dict[str, str] = field(default_factory=dict)
    # if the formatting before these attributes was reset with \plain
    is_plain: bool = False
    # if the formatting was changed after the tag for it was written
    is_changed: bool = False
    # what was written in the tag for it, empty if it has no tag
    written: dict[str, str] = field(default_factory=dict)
    # the formatting that the text in it inherits in the output
    inherited: dict[str, str] = field(default_factory=dict)


class Inline:
    """
    Make inline tags within lists.
    Logic:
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
        self.__run_level = run_level
        self.__write_to = better_mktemp()

    def __initiate_values(self) -> None:
        """
        Initiate all values.
        """
        self.__state_dict = {
            'default': self.__default_func,
            'after_open_bracket': self.__after_open_bracket_func,
        }
        self.__default_dict = {
            'ob<nu<open-brack': self.__found_open_bracket_func,
            'tx<nu<__________': self.__found_text_func,
            'tx<hx<__________': self.__found_text_func,
            'tx<ut<__________': self.__found_text_func,
            'mi<mk<inline-fld': self.__found_text_func,
            'text': self.__found_text_func,
            'cb<nu<clos-brack': self.__close_bracket_func,
            'mi<mk<par-end___': self.__end_para_func,
            'mi<mk<footnt-ope': self.__end_para_func,
            'mi<mk<footnt-ind': self.__end_para_func,
        }
        self.__after_open_bracket_dict = {
            'cb<nu<clos-brack': self.__close_bracket_func,
            'tx<nu<__________': self.__found_text_func,
            'tx<hx<__________': self.__found_text_func,
            'tx<ut<__________': self.__found_text_func,
            'text': self.__found_text_func,
            'mi<mk<inline-fld': self.__found_text_func,
            'ob<nu<open-brack': self.__found_open_bracket_func,
            'mi<mk<par-end___': self.__end_para_func,
            'mi<mk<footnt-ope': self.__end_para_func,
            'mi<mk<footnt-ind': self.__end_para_func,
            'cw<fd<field_____': self.__found_field_func,
        }
        self.__state = 'default'
        self.__brac_count = 0  # do I need this?
        self.__list_inline_list: list[Group] = []
        self.__body_inline_list: list[Group] = []
        # the formatting of the current paragraph definition and the index of
        # the group it is in, or -1 if it was reset with \plain or that group ended
        self.__paragraph_attrs: dict[str, str] = {}
        self.__paragraph_group = -1
        # the index of the group with the last \pard
        self.__pard_group = -1
        self.__groups_in_waiting_list = [0]
        self.__groups_in_waiting_body = [0]
        self.__groups_in_waiting = self.__groups_in_waiting_body
        self.__place = 'non_list'
        self.__inline_list = self.__body_inline_list
        self.__in_para = 0  # not in paragraph
        self.__char_dict = {
            # character info => ci
            'annotation': 'annotation',
            'blue______': 'blue',
            'bold______': 'bold',
            'caps______': 'caps',
            'char-style': 'character-style',
            'dbl-strike': 'double-strike-through',
            'emboss____': 'emboss',
            'engrave___': 'engrave',
            'font-color': 'font-color',
            'font-down_': 'subscript',
            'font-size_': 'font-size',
            'font-style': 'font-style',
            'font-up___': 'superscript',
            'footnot-mk': 'footnote-marker',
            'green_____': 'green',
            'hidden____': 'hidden',
            'italics___': 'italics',
            'outline___': 'outline',
            'red_______': 'red',
            'shadow____': 'shadow',
            'small-caps': 'small-caps',
            'strike-thr': 'strike-through',
            'subscript_': 'subscript',
            'superscrip': 'superscript',
            'underlined': 'underlined',
        }
        self.__caps_list = ['false']

    def __set_list_func(self, line: str) -> None:
        """
        Requires:
            line--line of text
        Returns:
            nothing
        Logic:
        """
        if self.__place == 'in_list':
            if self.__token_info == 'mi<mk<lst-tx-end':
                self.__place = 'not_in_list'
                self.__inline_list = self.__body_inline_list
                self.__groups_in_waiting = self.__groups_in_waiting_body
        elif self.__token_info == 'mi<mk<lst-tx-beg':
            self.__place = 'in_list'
            self.__inline_list = self.__list_inline_list
            self.__groups_in_waiting = self.__groups_in_waiting_list

    def __default_func(self, line: str) -> None:
        """
        Requires:
            line-- line of text
        Returns:
            nothing
        Logic:
            Write if not hardline break
        """
        if line.startswith('cw<ci') and self.__inline_list:
            self.__handle_control_word(line, at_start=False)
        action = self.__default_dict.get(self.__token_info)
        if action:
            action(line)
        self.__write_obj.write(line)

    def __found_open_bracket_func(self, line: str) -> None:
        """
        Requires:
            line -- current line of text
        Returns:
            nothing
        Logic:
            Change the state to 'after_open_bracket'
        """
        self.__state = 'after_open_bracket'
        self.__brac_count += 1
        self.__groups_in_waiting[0] += 1
        self.__inline_list.append(Group())

    def __after_open_bracket_func(self, line: str) -> None:
        """
        Requires:
            line --line of text
        Returns:
            nothing
        Logic:
            If the token is a control word for character info (cw<ci), use another
            method to add to the dictionary.
            Use the dictionary to get the appropriate function.
            Always print out the line.
        """
        if line[0:5] == 'cw<ci':  # calibre: bug in original function no diff between cw<ci and cw<pf
            self.__handle_control_word(line)
        else:
            action = self.__after_open_bracket_dict.get(self.__token_info)
            if action:
                self.__state = 'default'  # a non control word?
                action(line)
        self.__write_obj.write(line)

    def __handle_control_word(self, line: str, at_start: bool = True) -> None:
        """
        Required:
            line --line of text
            at_start --if the control word is at the start of the group
        Returns:
            nothing
        Logic:
            Handle the control word for inline groups.
            Add each name - value to a dictionary.
            If the font style of Symbol, Wingdings, or Dingbats is found,
            always mark this. I need this later to convert the text to
            the right utf.
        """
        # cw<ci<shadow_____<nu<true
        # self.__char_dict = {
        group = self.__inline_list[-1]
        if self.__token_info == 'cw<ci<plain_____':
            group.is_plain = group.is_changed = True
            group.attrs = {k: v for k, v in group.attrs.items() if k in NOT_RESET_BY_PLAIN}
            if self.__paragraph_group == len(self.__inline_list) - 1:
                self.__paragraph_group = -1
            return
        char_info = line[6:16]
        char_value = line[20:-1]
        name = self.__char_dict.get(char_info)
        if name and (at_start or name not in OF_WHOLE_GROUP):
            if char_info in {'font-up___', 'font-down_'} and char_value == '0.00' and group.attrs.get(name) == 'true':
                # \up0 and \dn0 do not end \super and \sub
                return
            if group.attrs.get(name) != char_value:
                group.attrs[name] = char_value
                group.is_changed = True
            if name in {'superscript', 'subscript'} and char_value not in {'false', '0.00'}:
                # only one of them is in effect
                group.attrs.pop('subscript' if name == 'superscript' else 'superscript', None)
            # if name == 'font-style':
            #     if char_value == 'Symbol':
            #         self.__write_obj.write('mi<mk<font-symbo\n')
            #     elif char_value == 'Wingdings':
            #         self.__write_obj.write('mi<mk<font-wingd\n')
            #     elif char_value == 'Zapf Dingbats':
            #         self.__write_obj.write('mi<mk<font-dingb\n')

    def __read_paragraph_definition(self, line: str) -> None:
        """
        Keep the formatting of the paragraph definition, which the groups in it
        inherit
        """
        if self.__token_info == 'mi<tg<open-att__' and line.startswith('mi<tg<open-att__<paragraph-definition<'):
            self.__paragraph_attrs = dict(re.findall(r'<([^<>]+)>([^<\n]*)', line))
            self.__paragraph_group = self.__pard_group
            if self.__pard_group > -1:
                # the paragraph definition comes after the formatting of the group it is in
                group = self.__body_inline_list[self.__pard_group]
                group.attrs = {k: v for k, v in group.attrs.items() if k in NOT_RESET_BY_PLAIN or k not in self.__paragraph_attrs}
        elif self.__token_info == 'cw<pf<par-def___':
            # the tag is written just before the text of the paragraph, other
            # groups can start before it
            self.__pard_group = len(self.__body_inline_list) - 1
        elif line == 'mi<tg<close_____<paragraph-definition\n':
            self.__paragraph_attrs = {}
            self.__paragraph_group = -1

    def __write_groups(self, first: int) -> None:
        """
        Write the tags of the groups from the index first on. In RTF a group
        starts with the formatting at its place, which is not always what the
        text in it inherits in the output, so write the differences too.
        """
        in_body = self.__place != 'in_list'
        paragraph_attrs = self.__paragraph_attrs if in_body else {}
        actual: dict[str, str] = {}
        inherited = inherited_formatting(paragraph_attrs)
        if paragraph_attrs.get('name', '').startswith('heading '):
            # by default headings are bold
            inherited['bold'] = 'true'
        for i, group in enumerate(self.__inline_list):
            if group.is_plain:
                actual = {}
            has_paragraph = in_body and i == self.__paragraph_group
            actual = inherited_formatting(actual | (paragraph_attrs if has_paragraph else {}) | group.attrs)
            if i < first:
                inherited = group.inherited
                continue
            group.written = dict(group.attrs)
            group.is_changed = False
            # groups without formatting, such as that of the whole document, need no tag
            if group.attrs or (i > 0 and (group.is_plain or has_paragraph)) or (in_body and self.__paragraph_group < 0):
                for name, default in INHERITED_FORMATTING.items():
                    if actual.get(name) != inherited.get(name):
                        group.written[name] = actual.get(name, default)
                inherited = actual
            group.inherited = inherited
            self.__write_open_tag(group.written)

    def __write_close_tag(self, attrs: dict[str, str]) -> None:
        if not attrs:
            return
        self.__write_obj.write('mi<tg<close_____<inline\n')
        if 'font-style' in attrs:
            self.__write_obj.write('mi<mk<font-end__\n')
        if 'caps' in attrs:
            self.__write_obj.write('mi<mk<caps-end__\n')

    def __update_tag(self) -> None:
        """
        If the formatting of the current group was changed after its tag was
        written, end the tag and write a new one
        """
        # the last group that has a tag, the ones after it are still waiting
        index = len(self.__inline_list) - 1 - self.__groups_in_waiting[0]
        if index >= 0 and self.__inline_list[index].is_changed:
            self.__write_close_tag(self.__inline_list[index].written)
            self.__groups_in_waiting[0] += 1

    def __write_open_tag(self, attrs: dict[str, str]) -> None:
        if not attrs:
            return
        if 'font-style' in attrs:
            self.__write_obj.write(f'mi<mk<font______<{attrs["font-style"]}\n')
        if 'caps' in attrs:
            self.__write_obj.write(f'mi<mk<caps______<{attrs["caps"]}\n')
        self.__write_obj.write('mi<tg<open-att__<inline' + ''.join(f'<{k}>{v}' for k, v in attrs.items()) + '\n')

    def __close_bracket_func(self, line: str) -> None:
        """
        Requires:
            line --line of text
        Returns:
            Nothing
        Logic:
            If there are no inline groups, do nothing.
            If a tag was written for the last group, write a close tag.
            If the tag contains font information, write a mk tag.
        """
        if len(self.__inline_list) == 0:
            # nothing to add
            return
        # always close out in a list, otherwise close out only if in a paragraph
        if (self.__place == 'in_list' or self.__in_para) and self.__groups_in_waiting[0] == 0:
            self.__write_close_tag(self.__inline_list[-1].written)
        self.__inline_list.pop()
        if self.__place != 'in_list':
            index = len(self.__inline_list)
            if self.__pard_group == index:
                self.__pard_group = -1
            if self.__paragraph_group == index:
                self.__paragraph_group = -1
                if self.__inline_list:
                    self.__inline_list[-1].is_changed = True
        if self.__groups_in_waiting[0] != 0:
            self.__groups_in_waiting[0] -= 1

    def __found_text_func(self, line: str) -> None:
        """
        Required:
            line--line of text
        Return:
            nothing
        Logic:
            Three cases:
            1. in a list. Simply write inline
            2. Not in a list
                Text can mark the start of a paragraph.
                If already in a paragraph, check to see if any groups are waiting
                to be added. If so, use another method to write these groups.
        """
        if self.__place == 'in_list':
            self.__update_tag()
            self.__write_inline()
        elif not self.__in_para:
            self.__in_para = 1
            self.__start_para_func(line)
        else:
            self.__update_tag()
            self.__write_inline()

    def __write_inline(self) -> None:
        '''
        Required:
            nothing
        Returns
            Nothing
        Logic:
            Method for writing inline when text is found.
            Only write those groups that are "waiting", or that have no
            tags yet.
            First, slice the list self.__inline list to get just the groups
            in waiting.
            Get the attributes of each group. If 'font-style' is in them,
            write a marker tag. (I will use this marker tag later when converting
            hext text to utf8.)
            Write a tag for the inline values.
        '''
        if self.__groups_in_waiting[0] != 0:
            last_index = -1 * self.__groups_in_waiting[0]
            inline_list = self.__inline_list[last_index:]
            if len(inline_list) <= 0:
                if self.__run_level > 3:
                    msg = f'self.__inline_list is {self.__inline_list}\n'
                    raise self.__bug_handler(msg)
                self.__write_obj.write('error\n')
                self.__groups_in_waiting[0] = 0
                return
            self.__write_groups(len(self.__inline_list) - len(inline_list))
        self.__groups_in_waiting[0] = 0

    def __end_para_func(self, line: str) -> None:
        """
        Requires:
            line -- line of text
        Returns:
            nothing
        Logic:
            Slice from the end the groups in waiting.
            Iterate through the list. If the dictionary contaings info, write
            a closing tag.
        """
        if not self.__in_para:
            return
        if self.__groups_in_waiting[0] == 0:
            inline_list = self.__inline_list
        else:
            last_index = -1 * self.__groups_in_waiting[0]
            inline_list = self.__inline_list[0:last_index]
        for group in inline_list:
            if group.written:
                if 'font-style' in group.written:
                    self.__write_obj.write('mi<mk<font-end__\n')
                if 'caps' in group.written:
                    self.__write_obj.write('mi<mk<caps-end__\n')
                self.__write_obj.write('mi<tg<close_____<inline\n')
        self.__in_para = 0

    def __start_para_func(self, line: str) -> None:
        """
        Requires:
            line -- line of text
        Returns:
            nothing
        Logic:
            Iterate through the self.__inline_list to get each dict.
            If the dict containst inline info, get the keys.
            Iterate through the keys and print out the key and value.
        """
        self.__write_groups(0)
        self.__groups_in_waiting[0] = 0

    def __found_field_func(self, line: str) -> None:
        """
        Just a default function to make sure I don't prematurely exit
        default state
        """
        pass

    def form_tags(self) -> None:
        """
        Requires:
            area--area to parse (list or non-list)
        Returns:
            nothing
        Logic:
            Read one line in at a time. Determine what action to take based on
            the state.
        """
        self.__initiate_values()
        with open_for_read(self.__file) as read_obj:
            with open_for_write(self.__write_to) as self.__write_obj:
                for line in read_obj:
                    token = line[0:-1]
                    self.__token_info = ''
                    if token in {
                        'tx<mc<__________<rdblquote',
                        'tx<mc<__________<ldblquote',
                        'tx<mc<__________<lquote',
                        'tx<mc<__________<rquote',
                        'tx<mc<__________<emdash',
                        'tx<mc<__________<endash',
                        'tx<mc<__________<bullet',
                    }:
                        self.__token_info = 'text'
                    else:
                        self.__token_info = line[:16]
                    self.__set_list_func(line)
                    self.__read_paragraph_definition(line)
                    action = self.__state_dict.get(self.__state)
                    if action is None:
                        sys.stderr.write('No matching state in module inline.py\n')
                        sys.stderr.write(self.__state + '\n')
                    else:
                        action(line)
        copy_obj = copy.Copy(bug_handler=self.__bug_handler)
        if self.__copy:
            copy_obj.copy_file(self.__write_to, 'inline.data')
        copy_obj.rename(self.__write_to, self.__file)
        os.remove(self.__write_to)
