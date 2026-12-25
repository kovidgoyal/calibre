# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Convert pml markup to and from html
"""

import io
import os
import re
from copy import deepcopy
from html import unescape
from typing import TYPE_CHECKING

from calibre import my_unichr, prepare_string_for_xml
from calibre.ebooks.metadata.toc import TOC

if TYPE_CHECKING:
    import unittest

    from calibre.ebooks.oeb.base import Manifest
    from calibre.ebooks.oeb.stylizer import Stylizer


# Stands in for double quotes in TOC titles, which are themselves stored in
# double quotes while the PML is being processed
TITLE_QUOTE = '\x02'


class PML_HTMLizer:
    STATES = [
        'i',
        'u',
        'd',
        'b',
        'sp',
        'sb',
        'h1',
        'h1c',
        'h2',
        'h3',
        'h4',
        'h5',
        'h6',
        'a',
        'ra',
        'c',
        'r',
        's',
        'l',
        'k',
        'FN',
        'SB',
    ]

    STATES_VALUE_REQ = [
        'a',
        'FN',
        'SB',
    ]

    STATES_VALUE_REQ_2 = [
        'ra',
    ]

    STATES_CLOSE_VALUE_REQ = [
        'FN',
        'SB',
    ]

    STATES_TAGS = {
        'h1': ('<h1 style="page-break-before: always;">', '</h1>'),
        'h1c': ('<h1>', '</h1>'),
        'h2': ('<h2>', '</h2>'),
        'h3': ('<h3>', '</h3>'),
        'h4': ('<h4>', '</h4>'),
        'h5': ('<h5>', '</h5>'),
        'h6': ('<h6>', '</h6>'),
        'sp': ('<sup>', '</sup>'),
        'sb': ('<sub>', '</sub>'),
        'a': ('<a href="#%s">', '</a>'),
        'ra': ('<span id="r%s"></span><a href="#%s">', '</a>'),
        'c': ('<div style="text-align: center; margin: auto;">', '</div>'),
        'r': ('<div style="text-align: right;">', '</div>'),
        't': ('<div style="margin-left: 5%;">', '</div>'),
        'T': ('<div style="text-indent: %s;">', '</div>'),
        'i': ('<span style="font-style: italic;">', '</span>'),
        'u': ('<span style="text-decoration: underline;">', '</span>'),
        'd': ('<span style="text-decoration: line-through;">', '</span>'),
        'b': ('<span style="font-weight: bold;">', '</span>'),
        'l': ('<span style="font-size: 150%;">', '</span>'),
        'k': ('<span style="font-size: 75%; font-variant: small-caps;">', '</span>'),
        'FN': (
            '<br /><br style="page-break-after: always;" /><div id="fn-%s"><p>',
            '</p><small><a href="#rfn-%s">return</a></small></div>',
        ),
        'SB': (
            '<br /><br style="page-break-after: always;" /><div id="sb-%s"><p>',
            '</p><small><a href="#rsb-%s">return</a></small></div>',
        ),
    }

    CODE_STATES = {
        'q': 'a',
        'x': 'h1',
        'X0': 'h2',
        'X1': 'h3',
        'X2': 'h4',
        'X3': 'h5',
        'X4': 'h6',
        'Sp': 'sp',
        'Sb': 'sb',
        'c': 'c',
        'r': 'r',
        'i': 'i',
        'I': 'i',
        'u': 'u',
        'o': 'd',
        'b': 'b',
        'B': 'b',
        'l': 'l',
        'k': 'k',
        'Fn': 'ra',
        'Sd': 'ra',
        'FN': 'FN',
        'SB': 'SB',
    }

    LINK_STATES = [
        'a',
        'ra',
    ]

    BLOCK_STATES = [
        'a',
        'ra',
        'h1',
        'h2',
        'h3',
        'h4',
        'h5',
        'h6',
        'sb',
        'sp',
    ]

    DIV_STATES = [
        'c',
        'r',
        'FN',
        'SB',
    ]

    SPAN_STATES = [
        'l',
        'k',
        'i',
        'u',
        'd',
        'b',
    ]

    NEW_LINE_EXCHANGE_STATES = {
        'h1': 'h1c',
    }

    def __init__(self) -> None:
        self.state = {}
        # toc consists of a tuple
        # (level, (href, id, text))
        self.toc: list[tuple[str, tuple[str, str, str]]] = []
        self.file_name = ''

    def prepare_pml(self, pml: str) -> str:
        # Give Chapters the form \\*='text'text\\*. This is used for generating
        # the TOC later.
        pml = re.sub(
            r'(?msu)(?P<c>\\x)(?P<text>.*?)(?P=c)',
            lambda match: '{}="{}"{}{}'.format(match.group('c'), self.strip_pml(match.group('text')), match.group('text'), match.group('c')),
            pml,
        )
        pml = re.sub(
            r'(?msu)(?P<c>\\X[0-4])(?P<text>.*?)(?P=c)',
            lambda match: '{}="{}"{}{}'.format(match.group('c'), self.strip_pml(match.group('text')), match.group('text'), match.group('c')),
            pml,
        )

        # Remove comments
        pml = re.sub(r'(?mus)\\v(?P<text>.*?)\\v', '', pml)

        # Remove extra white spaces.
        pml = re.sub(r'(?mus)[ ]{2,}', ' ', pml)
        pml = re.sub(r'(?mus)^[ ]*(?=.)', '', pml)
        pml = re.sub(r'(?mus)(?<=.)[ ]*$', '', pml)
        pml = re.sub(r'(?mus)^[ ]*$', '', pml)

        # Footnotes and Sidebars.
        pml = re.sub(
            r'(?mus)<footnote\s+id="(?P<target>.+?)">\s*(?P<text>.*?)\s*</footnote>',
            lambda match: '\\FN="{}"{}\\FN'.format(match.group('target'), match.group('text')) if match.group('text') else '',
            pml,
        )
        pml = re.sub(
            r'(?mus)<sidebar\s+id="(?P<target>.+?)">\s*(?P<text>.*?)\s*</sidebar>',
            lambda match: '\\SB="{}"{}\\SB'.format(match.group('target'), match.group('text')) if match.group('text') else '',
            pml,
        )

        # Convert &'s into entities so &amp; in the text doesn't get turned into
        # &. It will display as &amp;
        pml = pml.replace('&', '&amp;')

        # Replace \\a and \\U with either the unicode character or the entity.
        pml = re.sub(r'\\a(?P<num>\d{3})', lambda match: '&#{};'.format(match.group('num')), pml)
        pml = re.sub(r'\\U(?P<num>[0-9a-fA-F]{4})', lambda match: '{}'.format(my_unichr(int(match.group('num'), 16))), pml)

        pml = prepare_string_for_xml(pml)

        return pml

    def strip_pml(self, pml: str) -> str:
        pml = re.sub(r'\\C\d="[^"]*"', '', pml)
        pml = re.sub(r'\\Fn="[^"]*"', '', pml)
        pml = re.sub(r'\\Sd="[^"]*"', '', pml)
        pml = re.sub(r'\\.="[^"]*"', '', pml)
        pml = re.sub(r'\\X\d', '', pml)
        pml = re.sub(r'\\S[pbd]', '', pml)
        pml = re.sub(r'\\Fn', '', pml)
        # The \\a and \\U character codes are left in place, to be decoded along
        # with the rest of the document. Except for the double quote, which
        # would end the quoted title early.
        pml = re.sub(r'"|\\a034|\\U0022', TITLE_QUOTE, pml)
        pml = re.sub(r'\\(?!a\d{3}|U[0-9a-fA-F]{4}).', '', pml)
        pml = pml.replace('\r\n', ' ')
        pml = pml.replace('\n', ' ')
        pml = pml.replace('\r', ' ')
        pml = pml.strip()

        return pml

    def cleanup_html(self, html: str) -> str:
        old = html
        html = self.cleanup_html_remove_redundant(html)
        while html != old:
            old = html
            html = self.cleanup_html_remove_redundant(html)
        html = re.sub(r'(?imu)^\s*', '', html)
        return html

    def cleanup_html_remove_redundant(self, html: str) -> str:
        for key in self.STATES_TAGS:
            open, close = self.STATES_TAGS[key]
            if key in self.STATES_VALUE_REQ:
                html = re.sub(r'(?u){}\s*{}'.format(open % '.*?', close), '', html)
            else:
                html = re.sub(rf'(?u){open}\s*{close}', '', html)
        html = re.sub(r'(?imu)<p>\s*</p>', '', html)
        return html

    def start_line(self) -> str:
        start = ''

        state = deepcopy(self.state)
        div = []
        span = []
        other = []

        for key, val in state.items():
            if key in self.NEW_LINE_EXCHANGE_STATES and val[0]:
                state[self.NEW_LINE_EXCHANGE_STATES[key]] = val
                state[key] = [False, '']

        for key, val in state.items():
            if val[0]:
                if key in self.DIV_STATES:
                    div.append((key, val[1]))
                elif key in self.SPAN_STATES:
                    span.append((key, val[1]))
                else:
                    other.append((key, val[1]))

        for key, val in other + div + span:
            if key in self.STATES_VALUE_REQ:
                start += self.STATES_TAGS[key][0] % val
            elif key in self.STATES_VALUE_REQ_2:
                start += self.STATES_TAGS[key][0] % (val, val)
            else:
                start += self.STATES_TAGS[key][0]

        return f'<p>{start}'

    def end_line(self) -> str:
        end = ''

        div = []
        span = []
        other = []

        for key, val in self.state.items():
            if val[0]:
                if key in self.DIV_STATES:
                    div.append(key)
                elif key in self.SPAN_STATES:
                    span.append(key)
                else:
                    other.append(key)
        for key in span + div + other:
            if key in self.STATES_CLOSE_VALUE_REQ:
                end += self.STATES_TAGS[key][1] % self.state[key][1]
            else:
                end += self.STATES_TAGS[key][1]

        return f'{end}</p>'

    def process_code(self, code: str, stream: io.StringIO, pre: str = '') -> str:
        text = ''

        code = self.CODE_STATES.get(code, '')
        if not code:
            return text

        if code in self.DIV_STATES:
            # Ignore multiple T's on the same line. They do not have a closing
            # code. They get closed at the end of the line.
            if code == 'T' and self.state['T'][0]:
                self.code_value(stream)
                return text
            text = self.process_code_div(code, stream)
        elif code in self.SPAN_STATES:
            text = self.process_code_span(code, stream)
        elif code in self.BLOCK_STATES:
            text = self.process_code_block(code, stream, pre)
        else:
            text = self.process_code_simple(code, stream)

        self.state[code][0] = not self.state[code][0]

        return text

    def process_code_simple(self, code: str, stream: io.StringIO) -> str:
        text = ''

        if self.state[code][0]:
            if code in self.STATES_CLOSE_VALUE_REQ:
                text = self.STATES_TAGS[code][1] % self.state[code][1]
            else:
                text = self.STATES_TAGS[code][1]
        elif code in self.STATES_VALUE_REQ or code in self.STATES_VALUE_REQ_2:
            val = self.code_value(stream)
            if code in self.STATES_VALUE_REQ:
                text = self.STATES_TAGS[code][0] % val
            else:
                text = self.STATES_TAGS[code][0] % (val, val)
            self.state[code][1] = val
        else:
            text = self.STATES_TAGS[code][0]

        return text

    def process_code_div(self, code: str, stream: io.StringIO) -> str:
        text = ''

        # Close code.
        if self.state[code][0]:
            # Close all.
            for c in self.SPAN_STATES + self.DIV_STATES:
                if self.state[c][0]:
                    if c in self.STATES_CLOSE_VALUE_REQ:
                        text += self.STATES_TAGS[c][1] % self.state[c][1]
                    else:
                        text += self.STATES_TAGS[c][1]
            # Reopen the based on state.
            for c in self.DIV_STATES + self.SPAN_STATES:
                if code == c:
                    continue
                if self.state[c][0]:
                    if c in self.STATES_VALUE_REQ:
                        text += self.STATES_TAGS[self.CODE_STATES[c]][0] % self.state[c][1]
                    elif c in self.STATES_VALUE_REQ_2:
                        text += self.STATES_TAGS[self.CODE_STATES[c]][0] % (self.state[c][1], self.state[c][1])
                    else:
                        text += self.STATES_TAGS[c][0]
        # Open code.
        else:
            # Close all spans.
            for c in self.SPAN_STATES:
                if self.state[c][0]:
                    if c in self.STATES_CLOSE_VALUE_REQ:
                        text += self.STATES_TAGS[c][1] % self.state[c][1]
                    else:
                        text += self.STATES_TAGS[c][1]
            # Process the code
            if code in self.STATES_VALUE_REQ or code in self.STATES_VALUE_REQ_2:
                val = self.code_value(stream)
                if code in self.STATES_VALUE_REQ:
                    text += self.STATES_TAGS[code][0] % val
                else:
                    text += self.STATES_TAGS[code][0] % (val, val)
                self.state[code][1] = val
            else:
                text += self.STATES_TAGS[code][0]
            # Re-open all spans based on state
            for c in self.SPAN_STATES:
                if self.state[c][0]:
                    if c in self.STATES_VALUE_REQ:
                        text += self.STATES_TAGS[self.CODE_STATES[c]][0] % self.state[c][1]
                    elif c in self.STATES_VALUE_REQ_2:
                        text += self.STATES_TAGS[self.CODE_STATES[c]][0] % (self.state[c][1], self.state[c][1])
                    else:
                        text += self.STATES_TAGS[c][0]

        return text

    def process_code_span(self, code: str, stream: io.StringIO) -> str:
        text = ''

        # Close code.
        if self.state[code][0]:
            # Close all spans
            for c in self.SPAN_STATES:
                if self.state[c][0]:
                    if c in self.STATES_CLOSE_VALUE_REQ:
                        text += self.STATES_TAGS[c][1] % self.state[c][1]
                    else:
                        text += self.STATES_TAGS[c][1]
            # Re-open the spans based on state except for code which will be
            # left closed.
            for c in self.SPAN_STATES:
                if code == c:
                    continue
                if self.state[c][0]:
                    if c in self.STATES_VALUE_REQ:
                        text += self.STATES_TAGS[code][0] % self.state[c][1]
                    elif c in self.STATES_VALUE_REQ_2:
                        text += self.STATES_TAGS[code][0] % (self.state[c][1], self.state[c][1])
                    else:
                        text += self.STATES_TAGS[c][0]
        # Open code.
        elif code in self.STATES_VALUE_REQ or code in self.STATES_VALUE_REQ_2:
            val = self.code_value(stream)
            if code in self.STATES_VALUE_REQ:
                text += self.STATES_TAGS[code][0] % val
            else:
                text += self.STATES_TAGS[code][0] % (val, val)
            self.state[code][1] = val
        else:
            text += self.STATES_TAGS[code][0]

        return text

    def process_code_block(self, code: str, stream: io.StringIO, pre: str = '') -> str:
        text = ''

        # Close all spans
        for c in self.SPAN_STATES:
            if self.state[c][0]:
                if c in self.STATES_CLOSE_VALUE_REQ:
                    text += self.STATES_TAGS[c][1] % self.state[c][1]
                else:
                    text += self.STATES_TAGS[c][1]
        # Process the code
        if self.state[code][0]:
            # Close tag
            if code in self.STATES_CLOSE_VALUE_REQ:
                text += self.STATES_TAGS[code][1] % self.state[code][1]
            else:
                text += self.STATES_TAGS[code][1]
        # Open tag
        elif code in self.STATES_VALUE_REQ or code in self.STATES_VALUE_REQ_2:
            val = self.code_value(stream)
            if code in self.LINK_STATES:
                val = val.lstrip('#')
            if pre:
                val = f'{pre}-{val}'
            if code in self.STATES_VALUE_REQ:
                text += self.STATES_TAGS[code][0] % val
            else:
                text += self.STATES_TAGS[code][0] % (val, val)
            self.state[code][1] = val
        else:
            text += self.STATES_TAGS[code][0]

        # Re-open all spans if code was a div based on state
        for c in self.SPAN_STATES:
            if self.state[c][0]:
                if c in self.STATES_VALUE_REQ:
                    text += self.STATES_TAGS[code][0] % self.state[c][1]
                elif c in self.STATES_VALUE_REQ_2:
                    text += self.STATES_TAGS[code][0] % (self.state[c][1], self.state[c][1])
                else:
                    text += self.STATES_TAGS[c][0]

        return text

    def code_value(self, stream: io.StringIO) -> str:
        value = ''
        # state 0 is before =
        # state 1 is before the first "
        # state 2 is before the second "
        # state 3 is after the second "
        state = 0
        loc = stream.tell()

        c = stream.read(1)
        while c != '':
            if state == 0:
                if c == '=':
                    state = 1
                elif c != ' ':
                    # A code that requires an argument should have = after the
                    # code but sometimes has spaces. If it has anything other
                    # than a space or = after the code then we can assume the
                    # markup is invalid. We will stop looking for the value
                    # and continue to hopefully not lose any data.
                    break
            elif state == 1:
                if c == '"':
                    state = 2
                elif c != ' ':
                    # " should always follow = but we will allow for blank
                    # space after the =.
                    break
            elif state == 2:
                if c == '"':
                    state = 3
                    break
                else:
                    value += c
            c = stream.read(1)

        if state != 3:
            # Unable to complete the sequence to retrieve the value. Reset
            # the stream to the location it started.
            stream.seek(loc)
            value = ''

        return value.strip()

    def parse_pml(self, pml: str, file_name: str = '') -> str:
        pml = self.prepare_pml(pml)
        output = []

        self.state = {}
        self.toc = []
        self.file_name = file_name

        # t: Are we in an open \t tag set?
        # T: Are we in an open \T?
        # st: Did the \t start the line?
        # sT: Did the \T start the line?
        # et: Did the \t end the line?
        indent_state = {'t': False, 'T': False, 'st': False, 'sT': False, 'et': False}
        basic_indent = False
        adv_indent_val = ''
        # Keep track of the number of empty lines
        # between paragraphs. When we reach a set number
        # we assume it's a soft scene break.
        empty_count = 0

        for s in self.STATES:
            self.state[s] = [False, '']

        for line in pml.splitlines():
            parsed = []
            empty = True

            basic_indent = indent_state['t']
            indent_state['T'] = False
            # Determine if the \t starts the line or if we are
            # in an open \t block.
            if line.lstrip().startswith('\\t') or basic_indent:
                basic_indent = True
                indent_state['st'] = True
            else:
                indent_state['st'] = False
            # Determine if the \T starts the line.
            if line.lstrip().startswith('\\T'):
                indent_state['sT'] = True
            else:
                indent_state['sT'] = False
            # Determine if the \t ends the line.
            if line.rstrip().endswith('\\t'):
                indent_state['et'] = True
            else:
                indent_state['et'] = False

            if isinstance(line, bytes):
                line = line.decode('utf-8')
            line = io.StringIO(line)
            parsed.append(self.start_line())

            c = line.read(1)
            while c != '':
                text = ''

                if c == '\\':
                    c = line.read(1)

                    if c in 'qcriIuobBlk':
                        text = self.process_code(c, line)
                    elif c in 'FS':
                        l = line.read(1)
                        if f'{c}{l}' == 'Fn':
                            text = self.process_code('Fn', line, 'fn')
                        elif f'{c}{l}' == 'FN':
                            text = self.process_code('FN', line)
                        elif f'{c}{l}' == 'SB':
                            text = self.process_code('SB', line)
                        elif f'{c}{l}' == 'Sd':
                            text = self.process_code('Sd', line, 'sb')
                    elif c in 'xXC':
                        empty = False
                        # The PML was modified earlier so x and X put the text
                        # inside of ="" so we don't have do special processing
                        # for C.
                        t = ''
                        level = '0'
                        if c in 'XC':
                            level = line.read(1)
                        id = f'pml_toc-{len(self.toc)}'
                        value = self.code_value(line)
                        if c == 'x':
                            t = self.process_code(c, line)
                        elif c == 'X':
                            t = self.process_code(f'{c}{level}', line)
                        if not value or value == '':
                            text = t
                        else:
                            # The PML was XML escaped, TOC titles are plain text
                            self.toc.append((level, (os.path.basename(self.file_name), id, unescape(value).replace(TITLE_QUOTE, '"'))))
                            text = f'{t}<span id="{id}"></span>'
                    elif c == 'm':
                        empty = False
                        src = self.code_value(line)
                        text = f'<img src="images/{src}" />'
                    elif c == 'Q':
                        empty = False
                        id = self.code_value(line)
                        text = f'<span id="{id}"></span>'
                    elif c == 'p':
                        empty = False
                        text = '<br /><br style="page-break-after: always;" />'
                    elif c == 'n':
                        pass
                    elif c == 'w':
                        empty = False
                        text = f'<hr style="width: {self.code_value(line)}" />'
                    elif c == 't':
                        indent_state['t'] = not indent_state['t']
                    elif c == 'T':
                        # Ensure we only store the value on the first T set for the line.
                        if not indent_state['T']:
                            adv_indent_val = self.code_value(line)
                        else:
                            # We detected a T previously on this line.
                            # Don't replace the first detected value.
                            self.code_value(line)
                        indent_state['T'] = True
                    elif c == '-':
                        empty = False
                        text = '&shy;'
                    elif c == '\\':
                        empty = False
                        text = '\\'
                else:
                    if c != ' ':
                        empty = False
                    text = c
                parsed.append(text)
                c = line.read(1)

            if empty:
                empty_count += 1
                if empty_count == 2:
                    output.append('<p>&nbsp;</p>')
            else:
                empty_count = 0
                text = self.end_line()
                parsed.append(text)

                # Basic indent will be set if the \t starts the line or
                # if we are in a continuing \t block.
                if basic_indent:
                    # if the \t started the line and either it ended the line or the \t
                    # block is still open use a left margin.
                    if indent_state['st'] and (indent_state['et'] or indent_state['t']):
                        parsed.insert(0, self.STATES_TAGS['t'][0])
                        parsed.append(self.STATES_TAGS['t'][1])
                    # Use a text indent instead of a margin.
                    # This handles cases such as:
                    # \tO\tne upon a time...
                    else:
                        parsed.insert(0, self.STATES_TAGS['T'][0] % '5%')
                        parsed.append(self.STATES_TAGS['T'][1])
                # \t will override \T's on the line.
                # We only handle \T's that started the line.
                elif indent_state['T'] and indent_state['sT']:
                    parsed.insert(0, self.STATES_TAGS['T'][0] % adv_indent_val)
                    parsed.append(self.STATES_TAGS['T'][1])
                    indent_state['T'] = False
                    adv_indent_val = ''

                output.append(''.join(parsed))
            line.close()

        output = self.cleanup_html('\n'.join(output))

        return output

    def get_toc(self) -> TOC:
        """
        Toc can have up to 5 levels, 0 - 4 inclusive.

        This function will add items to their appropriate
        depth in the TOC tree. If the specified depth is
        invalid (item would not have a valid parent) add
        it to the next valid level above the specified
        level.
        """
        # Base toc object all items will be added to.
        n_toc = TOC()
        # Used to track nodes in the toc so we can add
        # sub items to the appropriate place in tree.
        t_l0 = None
        t_l1 = None
        t_l2 = None
        t_l3 = None

        for level, (href, id, text) in self.toc:
            if level == '0':
                t_l0 = n_toc.add_item(href, id, text)
                t_l1 = None
                t_l2 = None
                t_l3 = None
            elif level == '1':
                if t_l0 is None:
                    t_l0 = n_toc
                t_l1 = t_l0.add_item(href, id, text)
                t_l2 = None
                t_l3 = None
            elif level == '2':
                if t_l1 is None:
                    if t_l0 is None:
                        t_l1 = n_toc
                    else:
                        t_l1 = t_l0
                t_l2 = t_l1.add_item(href, id, text)
                t_l3 = None
            elif level == '3':
                if t_l2 is None:
                    if t_l1 is None:
                        if t_l0 is None:
                            t_l2 = n_toc
                        else:
                            t_l2 = t_l0
                    else:
                        t_l2 = t_l1
                t_l3 = t_l2.add_item(href, id, text)
            # Level 4.
            # Anything above 4 is invalid but we will count
            # it as level 4.
            else:
                if t_l3 is None:
                    if t_l2 is None:
                        if t_l1 is None:
                            if t_l0 is None:
                                t_l3 = n_toc
                            else:
                                t_l3 = t_l0
                        else:
                            t_l3 = t_l1
                    else:
                        t_l3 = t_l2
                t_l3.add_item(href, id, text)

        return n_toc


def pml_to_html(pml: str) -> str:
    hizer = PML_HTMLizer()
    return hizer.parse_pml(pml)


def footnote_sidebar_to_html(pre_id: str, id: str, pml: str) -> str:
    id = id.strip('\x01')
    if id.strip():
        html = (
            f'<br /><br style="page-break-after: always;" /><div id="{pre_id}-{id}">{pml_to_html(pml)}<small><a href="#r{pre_id}-{id}">return</a></small></div>'
        )
    else:
        html = f'<br /><br style="page-break-after: always;" /><div>{pml_to_html(pml)}</div>'
    return html


def footnote_to_html(id: str, pml: str) -> str:
    return footnote_sidebar_to_html('fn', id, pml)


def sidebar_to_html(id: str, pml: str) -> str:
    return footnote_sidebar_to_html('sb', id, pml)


def find_tests() -> unittest.TestSuite:
    import io
    import unittest
    from optparse import Values
    from unittest.mock import patch

    from calibre import CurrentDir
    from calibre.ebooks.conversion.plugins.pml_input import PMLInput
    from calibre.ebooks.metadata.opf2 import OPF
    from calibre.ebooks.pml import U_CHARS, unipmlcode
    from calibre.ebooks.pml.pmlml import PMLMLizer, curl_quotes
    from calibre.ptempfile import TemporaryDirectory
    from calibre.utils.logging import Log
    from calibre.utils.zipfile import ZipFile

    class PMLInputTest(unittest.TestCase):
        def test_pml_unicode_codes(self) -> None:
            # PML Output writes the codes in upper case
            for char in map(chr, U_CHARS):
                code = unipmlcode(char)
                self.assertEqual(pml_to_html(f'a{code}b'), f'<p>a{char}b</p>')
                self.assertEqual(pml_to_html(f'a\\U{code[2:].lower()}b'), f'<p>a{char}b</p>')
            # Accented Greek is not replaced by question marks
            self.assertNotIn('?', ''.join(map(unipmlcode, '\u0386\u03ac\u03ad\u03cc\u03ce\u0390\u03ca\u1f00\u1ff6')))
            # Only four digits are part of the code
            self.assertEqual(pml_to_html('\\U05D0bad'), '<p>\u05d0bad</p>')

        def test_pml_toc_titles(self) -> None:
            def titles(pml: str) -> list[str]:
                hizer = PML_HTMLizer()
                hizer.parse_pml(pml)
                return [title for level, (href, anchor, title) in hizer.toc]

            self.assertEqual(titles('\\x\\U05E9\\U010Ca\\U011b\\x'), ['\u05e9\u010ca\u011b'])
            self.assertEqual(titles('\\X1\\BCaf\\a233\\B \\a147a\\a148\\X1'), ['Caf\xe9 \u201ca\u201d'])
            self.assertEqual(titles('\\xa\\a034b\\U0022c\\x'), ['a"b"c'])
            self.assertEqual(titles('\\x\\q="#a"Say "hi"\\q now\\x'), ['Say "hi" now'])
            self.assertEqual(pml_to_html('\\xSay "hi"\\x').partition('</span>')[2], 'Say "hi"</h1></p>')
            for code in ('\\x{}\\x', '\\C0="{}"'):
                self.assertEqual(titles(code.format('A & <B> &amp;lt;')), ['A & <B> &amp;lt;'])

        def test_pml_toc_nesting(self) -> None:
            def nesting(toc: TOC) -> list[tuple[str | None, list]]:
                return [(item.text, nesting(item)) for item in toc]

            hizer = PML_HTMLizer()
            hizer.parse_pml('\\xOne\\x\n\\X1a\\X1\n\\X2b\\X2\n\\xTwo\\x\n\\X1c\\X1\n\\C1="d"text\n\\X0Three\\X0')
            self.assertEqual(nesting(hizer.get_toc()), [('One', [('a', [('b', [])])]), ('Two', [('c', []), ('d', [])]), ('Three', [])])

        def test_pmlz_toc_order(self) -> None:
            buf = io.BytesIO()
            with ZipFile(buf, 'w') as zf:
                for name in 'abc':
                    zf.writestr(f'{name}.pml', f'\\x{name}\\x')
            # glob() returns files in arbitrary order
            unsorted_glob = patch('glob.glob', lambda pattern: [pattern.replace('*', name) for name in 'bca'] if pattern.endswith('.pml') else [])
            with TemporaryDirectory() as tdir, CurrentDir(tdir), unsorted_glob:
                opf = PMLInput(None).convert(buf, Values(), 'pmlz', Log(level=Log.ERROR), {})
                with open(opf, 'rb') as f:
                    book = OPF(f, tdir)
                assert book.toc is not None
                self.assertEqual([item.text for item in book.toc], ['a', 'b', 'c'])

        def test_pml_output_a_circumflex(self) -> None:
            writer = PMLMLizer(Log())
            writer.opts = Values({'remove_paragraph_spacing': False})
            self.assertEqual(pml_to_html(writer.clean_text('\xc2ge\xa0d\u2019or')), '<p>\xc2ge d\u2019or</p>')
            html = '<p>a</p><p>\xc2</p>'
            self.assertEqual(writer.prepare_text(html), html)

        def test_pml_output_quoted_titles(self) -> None:
            title = curl_quotes('"Say" ("hi") 5" x')
            self.assertEqual(title, '\u201cSay\u201d (\u201chi\u201d) 5\u201d x')
            writer = PMLMLizer(Log())
            writer.opts = Values({'remove_paragraph_spacing': False})
            pml = writer.clean_text(f'\\C0="{title}"')
            hizer = PML_HTMLizer()
            hizer.parse_pml(pml)
            self.assertEqual([t[1][2] for t in hizer.toc], [title])

        def test_pml_output_text_after_comment(self) -> None:
            from typing import cast

            from lxml import etree

            root = etree.fromstring('<p xmlns="http://www.w3.org/1999/xhtml">a<!-- c --> \\c b</p>')
            writer = PMLMLizer(Log())
            text = writer.dump_text(root[0], cast('Stylizer', None), cast('Manifest.Item', None))
            self.assertEqual(text, [' \\\\c b'])
            root = etree.fromstring('<pre xmlns="http://www.w3.org/1999/xhtml">a<!-- c -->\n\\c\nb</pre>')
            text = writer.dump_text(root[0], cast('Stylizer', None), cast('Manifest.Item', None))
            self.assertEqual(text, ['\n\\\\c\nb'])

        def test_pml_output_text_after_hidden_element(self) -> None:
            from typing import cast

            from lxml import etree

            class HiddenStylizer:
                def style(self, elem: object) -> dict[str, str]:
                    return {'display': 'none', 'visibility': 'visible'}

            writer = PMLMLizer(Log())
            for tag, expected in (('p', ' \\\\c b'), ('pre', '\n\\\\c\nb')):
                with self.subTest(tag=tag):
                    root = etree.fromstring(f'<{tag} xmlns="http://www.w3.org/1999/xhtml">a<span>h</span>\n\\c\nb</{tag}>')
                    text = writer.dump_text(root[0], cast('Stylizer', HiddenStylizer()), cast('Manifest.Item', None))
                    self.assertEqual(''.join(text), expected)

        def test_pml_output_preformatted_line_breaks(self) -> None:
            from collections import defaultdict
            from typing import cast

            from lxml import etree

            class PlainStylizer:
                def style(self, elem: object) -> dict[str, str]:
                    return defaultdict(str)

            root = etree.fromstring('<div xmlns="http://www.w3.org/1999/xhtml"><pre>a\n\\b<b>c\nd</b>\ne</pre>f\ng</div>')
            writer = PMLMLizer(Log())
            text = writer.dump_text(root, cast('Stylizer', PlainStylizer()), cast('Manifest.Item', None))
            self.assertEqual(''.join(text), 'a\n\\\\b\\Bc\nd\\B\ne' + 'f g\n\n')

        def test_pml_output_indented_preformatted_text(self) -> None:
            from typing import cast

            from lxml import etree

            class IndentStyle(dict[str, str]):
                marginLeft, height = 10, 100

            class IndentStylizer:
                def style(self, elem: object) -> IndentStyle:
                    return IndentStyle({
                        k: ''
                        for k in (
                            'display',
                            'visibility',
                            'page-break-before',
                            'page-break-after',
                            'font-weight',
                            'font-style',
                            'text-decoration',
                            'text-align',
                        )
                    })

            root = etree.fromstring('<pre xmlns="http://www.w3.org/1999/xhtml">\na\n\nb\n</pre>')
            writer = PMLMLizer(Log())
            text = writer.dump_text(root, cast('Stylizer', IndentStylizer()), cast('Manifest.Item', None))
            self.assertIn('\\T="10%"\n\\T="10%"a\n\n\\T="10%"b\n', ''.join(text))

    return unittest.defaultTestLoader.loadTestsFromTestCase(PMLInputTest)
