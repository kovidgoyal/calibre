# License: GPLv3 Copyright: 2011, Leigh Parry <leighparry@blueyonder.co.uk>

"""
Transform OEB content into Textile formatted plain text
"""

import re
from functools import partial
from typing import TYPE_CHECKING

from lxml import etree

from calibre import xml_replace_entities
from calibre.ebooks import unit_convert
from calibre.ebooks.htmlz.oeb2html import OEB2HTML
from calibre.ebooks.oeb.base import XHTML, XHTML_NS, barename, namespace, rewrite_links
from calibre.ebooks.oeb.stylizer import Stylizer
from calibre.ebooks.textile.functions import Textile
from calibre.ebooks.textile.unsmarten import unsmarten

if TYPE_CHECKING:
    from optparse import Values

    from lxml.etree import _Attrib, _Element

    from calibre.ebooks.oeb.base import Manifest, OEBBook
    from calibre.ebooks.oeb.stylizer import Style


# Stand-ins, invalid in XML, for characters from the book that tidy_up() must not
# confuse with markup
STAR, UNDERSCORE, PERCENT, LINK_START = '\x01\x02\x03\x04'
PROTECTED_CHARS = str.maketrans({'*': STAR, '_': UNDERSCORE, '%': PERCENT})
# Stand-ins for the ends of a code span, whose markup depends on the finished text
CODE_START, CODE_END = '\x05\x06'
# Stand-ins for the end of a link, which may need brackets around it, unless it is
# in code, where the text is literal
LINK_END, LITERAL_LINK_END = '\x07\x08'
# Stand-ins for the start and end of super/sub-scripts, which may need brackets around them
SCRIPT_START, SCRIPT_END = '\x0e\x0f'
# Stand-in for the start of the prefix of a block, such as a paragraph, which Textile
# only recognises after a blank line. Removed at the end of tidy_up(), so that until
# then text of the book is not mistaken for a prefix
BLOCK_START = '\x10'
# The parts of such a prefix, as written by build_block(): the tag, the id and then
# the padding, alignment and colors, ending in a period
BLOCK_ID = r'\(#([^)\n]*)\)'
BLOCK_ATTRIBUTES = r'[()]*[<>=]{0,2}(?:\{[^}\n]*\})?\.'
# Stand-in for the end of a table, which has to be followed by a blank line
TABLE_END = '\x11'
# Stand-in put before text that Textile would read as attributes after a marker
TEXT_START = '\x12'
# Stand-ins for the start and end of a span with colors or an id, which may need brackets around it
SPAN_START, SPAN_END = '\x13\x14'
# A span that is only an anchor, which is removed if nothing links to it
ANCHOR = re.compile(rf'{SPAN_START}\(#[^)\n]*\){SPAN_END}')
# What can precede the first text of a list item or quote: white space, soft scene
# breaks, anchors and the prefixes of paragraphs and headings
LEADING = re.compile(rf'(?:[ \t\r\n]|(?<=\n\n)\xa0+|{ANCHOR.pattern}|{BLOCK_START}(?:p|h[1-6])(?:{BLOCK_ID})?{BLOCK_ATTRIBUTES} )*')
# Stand-in put inside [1] and the like, which Textile reads as a footnote when it follows a word
FOOTNOTE_GUARD = '\x15'
# Text that Textile does not treat as part of the markup around it
EMPTY_SPAN = '<span></span>'
# A | that does not split the cell of a table. Textile only recognises <notextile>
# after white space or some characters, such as the end of a tag.
LITERAL_PIPE = f'{EMPTY_SPAN}<notextile>|</notextile>'
TABLE_PARTS = ('table', 'thead', 'tbody', 'tfoot', 'tr', 'td', 'th')
# What Textile reads as the attributes of a table cell at its start, _ making it a header
CELL_ATTRIBUTES = re.compile(r'_|(?:[<>=^~\\/(){}\[\]][^\s|]*)?\. ')

# Elements whose markup starts with a prefix that the markers of a style must follow
PREFIXED_TAGS = ('blockquote', 'li', 'td', 'th', 'dt', 'dd')
# Elements whose colors are not written as those of a style or span
UNCOLORED_TAGS = ('body', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'hr', 'a', 'img', 'br', 'pre',
                  'sup', 'sub', 'cite', *TABLE_PARTS)  # fmt: skip
# Markers cannot span these elements, so an element containing any of them is not styled
# as a whole, only its own text is, and its children inherit the style
BLOCK_TAGS = ('p', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol', 'li', 'dl', 'dt', 'dd',
              'blockquote', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'td', 'th', 'pre', 'hr')  # fmt: skip


def line_break(styles: list[str]) -> tuple[str, str]:
    """
    The markers that close the open styles before a line break and the ones that open them
    again after it, styles being the opening markers
    """
    markers = [style.partition('{')[0] for style in reversed(styles)]
    closing = ''.join(SPAN_END if m == SPAN_START else m[::-1].replace('[', ']') for m in markers)
    return closing, ''.join(styles)


def has_blocks(elem: _Element) -> bool:
    return next(elem.iterdescendants(*map(XHTML, BLOCK_TAGS)), None) is not None


def starts_block(elem: _Element) -> bool:
    """
    Whether elem is a paragraph at the start of a list item or quote, which has to follow
    the prefix of that block on the same line
    """
    while (parent := elem.getparent()) is not None:
        if parent[0] is not elem or (parent.text or '').strip():
            break
        assert isinstance(parent.tag, str)  # only elements have children
        tag = barename(parent.tag)
        if tag in ('li', 'blockquote'):
            return True
        if tag != 'div':
            break
        elem = parent
    return False


def is_code_block(pre: _Element) -> bool:
    """Whether all the text of a <pre> is in a single <code>, making it a bc. block"""
    if len(pre) != 1 or pre[0].tag != XHTML('code'):
        return False
    return not f'{pre.text or ""}{pre[0].tail or ""}'.strip(' \t\r\n')


def has_stray_content(table: _Element) -> bool:
    """Whether there is text or an element between the parts of a table, outside its cells"""
    allowed = tuple(map(XHTML, (*TABLE_PARTS[1:], 'caption', 'colgroup', 'col')))
    for part in table.iter(*map(XHTML, ('table', 'thead', 'tbody', 'tfoot', 'tr'))):
        if (part.text or '').strip(' \t\r\n'):
            return True
        for child in part:
            if (child.tail or '').strip(' \t\r\n') or (isinstance(child.tag, str) and child.tag not in allowed):
                return True
    return False


def is_data_table(elem: _Element) -> bool:
    """
    Whether the table that elem is a part of can be written as a Textile table. Textile
    cannot nest tables or put them in list items and quotes, and all their text has to be
    in cells.
    """
    table = elem if elem.tag == XHTML('table') else next(elem.iterancestors(XHTML('table')), None)
    if table is None or next(table.iterdescendants(XHTML('table')), None) is not None or has_stray_content(table):
        return False
    return next(table.iterancestors(XHTML('li'), XHTML('blockquote')), None) is None


def join_first_line(content: str, has_list: bool) -> str:
    """
    Textile only recognises a list item or quote when its text follows the marker on
    the same line. Remove what separates them, keeping the anchors.
    """
    lead = LEADING.match(content)
    assert lead is not None  # the pattern can match nothing
    anchors = ''.join(f'{SPAN_START}(#{id_}){SPAN_END}' for id_ in re.findall(BLOCK_ID, lead[0]))
    rest = content[lead.end() :]
    # A block with a marker of its own has to stay on its own line
    if rest.startswith((BLOCK_START, '***')) or (has_list and re.match(r'[*#]+ ', rest)):
        return f'{anchors}\xa0\n{rest}'
    return anchors + rest


def guard_text(match: re.Match[str]) -> str:
    """
    Textile reads text such as (a), [b] or :c following the opening marker of a style or link
    as its class, language, citation, etc. and removes it from the text. Put an empty span in front of
    such text to prevent that.
    """
    markup = match.group(1)
    text = match.string[match.end() : match.string.find('\n', match.end()) % (len(match.string) + 1)]
    attributes = re.match(Textile.c, text)
    assert attributes is not None  # the pattern can match nothing
    # Outside of links, a bracketed group followed by white space or the closing marker is kept
    kept = LINK_START not in markup and re.match(r'(?:\([^()]*\)|\[[^\]]*\]|\{[^{}]*\})(?:\s|[*_+-]\]|$)', text)
    eaten = (attributes.end() and not kept) or re.match(r':\S', text)
    return markup + (EMPTY_SPAN if eaten else '')


def protect(text: str) -> str:
    return text.translate(PROTECTED_CHARS)


def escape_html(text: str) -> str:
    # Only text that looks like an entity or a tag, to keep the output readable
    text = re.sub(r'&(?=#?\w+;)', '&amp;', text)
    return re.sub(r'<(?=[a-zA-Z/!?])', '&lt;', text)


def format_code_span(match: re.Match[str]) -> str:
    code = match.group(1)
    if not code:
        return ''
    text, start = match.string, match.start()
    before = text[start - 1] if start else ' '
    # Textile only recognises @ after some characters. Also, the content must
    # not end the span early, be read as markup or be changed by TXT Input.
    if (before.isspace() or before in '[({>|') and re.search(r'@|==|<(?:code|pre|notextile)\b', code) is None and xml_replace_entities(code) == code:
        # In a table, macros are expanded before an @ that follows | is seen
        return f' @{code}@' if before == '|' else f'@{code}@'
    return f'<code><notextile>{escape_html(code)}</notextile></code>'


def format_link(match: re.Match[str]) -> str:
    text, url = match.groups()
    # A " would end the text of the link, except in code, which Textile reads before links
    parts = re.split(f'({CODE_START}[^{CODE_END}]*{CODE_END})', text)
    parts[::2] = [p.replace('"', '&quot;') for p in parts[::2]]
    link = f'"{"".join(parts)}":{url}'
    # Without brackets, Textile only ends the URL at white space, ignoring some
    # punctuation before it
    after = r'[.,:!?]*(?:\s|$)' if '(' in url else r'\)?[.,:!?]*(?:\s|$)'
    if re.fullmatch(r'[-A-Za-z0-9+&@#/?=~_(|!:,.;]*[-A-Za-z0-9+&@#/=~_|]', url) and re.match(after, match.string[match.end() :]):
        return link
    return f'[{link}]'


def format_script(match: re.Match[str]) -> str:
    marker, content = match.groups()
    # Textile does not allow white space next to the markers
    text = content.strip()
    # A line break in a table cell is written as <br />
    if not text.replace('<br />', '').strip():
        return content
    leading = content[: len(content) - len(content.lstrip())]
    trailing = content[len(content.rstrip()) :]
    # Textile only recognises images next to white space or brackets
    text = re.sub(r'(?<!\[)(![<>=]?[^\s!(]+(?:\([^)\n]*\))?!)(?!\])', r'[\1]', text)
    # An unpaired marker earlier in the line would pair up with the opening one
    line = match.string[match.string.rfind('\n', 0, match.start()) + 1 : match.start()]
    unpaired = len(re.findall(f'(?<!{SCRIPT_START}){re.escape(marker)}', line)) % 2
    # The markers also cannot be used for text that spans lines, contains the marker,
    # as nested scripts do, or starts like a language code, so use HTML tags
    if unpaired or marker in text or '\n' in text or '<br />' in text or re.match(r'\[[a-zA-Z][-\w]*\]', text):
        tag = Textile.span_tags[marker]
        ans = f'<{tag}>{text}</{tag}>'
    else:
        ans = f'{marker}{text}{marker}'
        before = match.string[match.start() - 1 : match.start()] + leading
        after = trailing + match.string[match.end() : match.end() + 1]
        # Without brackets, Textile only recognises the markers next to white space or some punctuation
        if not re.search(r'(?:^|[\s(])$', before) or not re.match(r'$|[\s.,;:!?)]', after):
            ans = f'[{ans}]'
    return leading + ans + trailing


def format_span(match: re.Match[str]) -> str:
    id_, css, content = match.groups()
    # Textile does not allow white space next to the markers
    text = content.strip()
    if not id_ and (not css or not text):
        return content
    if not text:
        return f'<span id="{id_[2:-1]}"></span>'
    leading = content[: len(content) - len(content.lstrip())]
    trailing = content[len(content.rstrip()) :]
    # An unpaired % earlier in the line would pair up with the opening marker
    line = match.string[match.string.rfind('\n', 0, match.start()) + 1 : match.start()]
    unpaired = len(re.findall(f'[%{PERCENT}]', line)) % 2
    # The markers also cannot be used for text that contains a %, as nested spans do, or a line break
    if unpaired or re.search(f'[%{PERCENT}\n]|<br />', text):
        content = escape_percent(content)
        attributes = f' id="{id_[2:-1]}"' if id_ else ''
        if css:
            attributes += ' style="{}"'.format(css[1:-1].replace('"', "'"))
        return f'<span{attributes}>{content}</span>'
    ans = f'%{id_ or ""}{css or ""}{text}%'
    before = match.string[match.start() - 1 : match.start()] + leading
    after = trailing + match.string[match.end() : match.end() + 1]
    # Without brackets, Textile only recognises the markers next to white space or some punctuation
    if not re.search(r'(?:^|[\s(])$', before) or not re.match(r'$|[\s.,;:!?)]', after):
        ans = f'[{ans}]'
    return leading + ans + trailing


def escape_percent(content: str) -> str:
    """
    Textile reads the text between two % as a span, even inside a <span> tag, so write the
    % of the book as entities. Code and the addresses of links are literal and keep theirs.
    """
    parts = re.split(r'(@[^@\n]*@|<code>(?s:.*?)</code>|":[^\s"]+)', content)
    if sum(p.count(PERCENT) for p in parts[::2]) > 1:
        parts[::2] = [p.replace(PERCENT, '&#37;') for p in parts[::2]]
    return ''.join(parts)


class TextileMLizer(OEB2HTML):
    MAX_EM = 10

    def extract_content(self, oeb_book: OEBBook, opts: Values) -> str:
        self.log.info('Converting XHTML to Textile formatted TXT...')
        self.opts = opts
        self.in_pre = False
        self.in_code = False
        self.in_cell = False
        self.links = {}
        self.list = []
        self.our_links = []
        self.in_a_link = False
        self.our_ids = []
        self.images = {}
        self.id_no_text = ''
        self.style_embed = []
        self.remove_space_after_newline = False
        self.base_hrefs = [item.href for item in oeb_book.spine]
        self.map_resources(oeb_book)

        self.style_bold = False
        self.style_italic = False
        self.style_under = False
        self.style_strike = False
        self.style_smallcap = False

        txt = self.mlize_spine(oeb_book)
        if self.opts.unsmarten_punctuation:
            # Textile does not expand macros in code, so leave code unchanged
            parts = re.split(f'({CODE_START}[^{CODE_END}]*{CODE_END}|<pre><notextile>(?s:.*?)</notextile></pre>)', txt)
            parts[::2] = map(unsmarten, parts[::2])
            txt = ''.join(parts)

        # Do some tidying up
        txt = self.tidy_up(txt)

        return txt

    def mlize_spine(self, oeb_book: OEBBook) -> str:
        output = ['']
        for item in oeb_book.spine:
            self.log.debug(f'Converting {item.href} to Textile formatted TXT...')
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            self.rewrite_ids(root, item)
            if self.opts.keep_image_references:
                self.set_missing_image_sources(root, item)
            rewrite_links(root, partial(self.rewrite_link, page=item))
            stylizer = Stylizer(root, item.href, oeb_book, self.opts, self.opts.output_profile)
            body = root.find(XHTML('body'))
            assert body is not None
            output += self.dump_text(body, stylizer)
            output.append('\n\n')
        return ''.join(output)

    def tidy_up(self, text: str) -> str:
        # May need tweaking and finetuning
        def check_escaping(text: str, tests: list[str]) -> str:
            for t in tests:
                # I'm not checking for duplicated spans '%' as any that follow each other were being incorrectly merged
                txt = f'{t}'
                if txt != '%':
                    text = re.sub(r'([^' + t + '|^\n])' + t + r'\]\[' + t + '([^' + t + '])', r'\1\2', text)
                    text = re.sub(r'([^' + t + '|^\n])' + t + t + '([^' + t + '])', r'\1\2', text)
                # Keep the brackets when the text itself starts or ends with one of these characters
                edge = f'[{STAR}{UNDERSCORE}]'
                inner = f'(?!{edge})[a-zA-Z0-9 \'",.*_{STAR}{UNDERSCORE}]+(?<!{edge})'
                # Textile does not recognise markers next to other markers without brackets
                text = re.sub(rf'(\s|[\'"{LINK_START}])\[(' + t + inner + t + r')\](?=\s|[\'"?!,.])', r'\1\2', text)
            return text

        text = re.sub(f'\n*{TABLE_END}[ \n]*', '\n\n', text)
        # Keep BLOCK_START through cleanup so literal lines like "p." survive.
        para = BLOCK_START + 'p'
        suffix = f'(?:{BLOCK_ID})?{BLOCK_ATTRIBUTES}'

        # The opening markers of styles and links, with the attributes added to them
        opening = rf'\[?(?:[*_+\-~^%]|\?\?)|{LINK_START}|{SPAN_START}|{SCRIPT_START}[~^]'
        attributes = r'\{[^}\n]*\}|\(#[^)\n]*\)\xa0?'
        text = re.sub(f'((?:(?:{opening})(?:{attributes})*)+){TEXT_START}', guard_text, text).replace(TEXT_START, '')

        # Now tidyup links and ids - remove ones that don't have a corresponding opposite
        if self.opts.keep_links:
            for i in self.our_links:
                if i[0] == '#':
                    if i not in self.our_ids:
                        text = re.sub(f'{LINK_START}([^{LINK_START}]*)":{i}[{LINK_END}{LITERAL_LINK_END}]', r'\1', text)
            for i in self.our_ids:
                if i not in self.our_links:
                    # Remove anchors entirely, as they affect how the following markup is written
                    text = text.replace(f'{SPAN_START}({i}){SPAN_END}', '')
                    text = re.sub(r'%?\(' + i + '\\)\xa0?%?', '', text)

        # A wrapper starting with another block has no text of its own. Unused IDs
        # were removed above, so one that still has an ID is the destination of a
        # link, which is moved into the following block, if it can hold markup.
        removable = rf'(?!\(#){suffix}'
        text = re.sub(rf'\n{para}{removable} (?=\n{BLOCK_START})', '', text)
        wrapper = rf'\n{para}{BLOCK_ID}{BLOCK_ATTRIBUTES} \n({BLOCK_START}(?:p|h[1-6]|bq){suffix} )(?!\n)'
        num = 1
        while num:  # innermost first, as they can be nested
            text, num = re.subn(wrapper, r'\n\2<span id="\1"></span>', text)
        text = re.sub(rf'(?<=[^\n])\n(?={BLOCK_START})', '\n\n', text)

        # Remove obvious non-needed escaping
        text = check_escaping(text, [r'\*', '_', r'\*'])
        text = text.replace(STAR, '*').replace(UNDERSCORE, '_')
        # remove empty spans
        text = re.sub(r'%\xa0+', r'%', text)
        # remove empty spans - MAY MERGE SOME ?
        text = text.replace('%%', '')
        # remove spans from tagged output
        text = re.sub(r'%([_+*-]+)%', r'\1', text)
        # remove spaces before a newline
        text = re.sub(r' +\n', r'\n', text)
        # remove newlines at top of file
        text = re.sub(r'^\n+', '', text)

        # reduce blank lines
        text = re.sub(r'\n{3}', f'\n\n{para}. \n\n', text)
        text = re.sub(rf'%\n({para}[<>=]{{0,2}}\.)', r'%\n\n\1', text)
        # Check span following blank para
        text = re.sub(r'\n+ +%', r' %', text)
        text = re.sub(rf'{para}[<>=]{{1,2}}\.\n\n?', '', text)
        # blank paragraph
        text = re.sub(rf'\n({para}{suffix})\n', r'\n\1 \n\n', text)
        # blank paragraph
        text = re.sub(r'\n\n\xa0(?=[^\n])', f'\n\n{para}. \xa0', text)  # keep the indentation
        text = text.replace('\n\n\xa0', f'\n\n{para}. ')
        # blank paragraph
        text = re.sub(rf'(?m)\n{para}[<>=]{{1,2}}\. \xa0(?=[ \xa0]*$)', f'\n{para}. ', text)
        text = re.sub(rf'(^|\n){para}{removable} ?\n(?={para})', r'\1', text)
        text = re.sub(rf'\n{para}\. \n(?={BLOCK_START}(?:p|h[1-6]))', '\n', text)
        # sort out spaces in tables
        text = re.sub(r' {2,}\|', r' |', text)

        # Now put back spaces removed earlier as they're needed here
        text = re.sub(rf'(?m)^({para}{suffix})$(?=\n)', r'\1 ', text)
        # reduce blank lines
        text = re.sub(r' \n\n\n', r' \n\n', text)

        # A match must not extend past the start or end of another link
        link_part = f'([^{LINK_START}{LINK_END}{LITERAL_LINK_END}]*)'
        text = re.sub(f'{LINK_START}{link_part}":{link_part}{LINK_END}', format_link, text)
        # Literal links and the outer one of nested links are left as is
        text = text.replace(LINK_START, '"').replace(LINK_END, '').replace(LITERAL_LINK_END, '')
        text = re.sub(f'{CODE_START}([^{CODE_END}]*){CODE_END}', format_code_span, text)
        num = 1
        while num:  # innermost first, as they can be nested
            text, num = re.subn(rf'{SPAN_START}(\(#[^)\n]*\))?(\{{[^}}\n]*\}})?([^{SPAN_START}{SPAN_END}]*){SPAN_END}', format_span, text)
        num = 1
        while num:
            text, num = re.subn(f'{SCRIPT_START}([~^])([^{SCRIPT_START}{SCRIPT_END}]*){SCRIPT_END}', format_script, text)

        # An empty paragraph at the end has nothing to separate
        text = re.sub(rf'(?:(?:^|\n+){BLOCK_START}(?:p|h[1-6]|bq){removable} *)+(?=\n*$)', '', text)
        text = re.sub(rf'(?m)^({BLOCK_START}(?:h[1-6]|bq){suffix})$', r'\1 ', text)
        text = text.replace(BLOCK_START, '')

        text = re.sub(rf'(?<=\w)\[{FOOTNOTE_GUARD}', '&#91;', text).replace(FOOTNOTE_GUARD, '')

        return text.replace(PERCENT, '%')

    def remove_newlines(self, text: str) -> str:
        text = text.replace('\r\n', ' ')
        text = text.replace('\n', ' ')
        text = text.replace('\r', ' ')
        # Condense redundant spaces created by replacing newlines with spaces.
        text = re.sub(r'[ ]{2,}', ' ', text)
        text = re.sub(r'\t+', '', text)
        if self.remove_space_after_newline == True:  # ruff: ignore[true-false-comparison]
            text = re.sub(r'^ +', '', text)
            self.remove_space_after_newline = False
        return text

    def check_styles(self, style: Style) -> str:
        txt = '{'
        if self.opts.keep_color:
            if 'color' in style.cssdict() and style['color'] != 'black':
                color = style.color
                assert isinstance(color, str)  # a validated CSS color or the 'black' default
                txt += 'color:' + color + ';'
            if 'background' in style.cssdict():
                background = style['background']
                assert isinstance(background, str)  # concatenating a non-str would raise anyway
                txt += 'background:' + background + ';'
        txt += '}'
        if txt == '{}':
            txt = ''
        return txt

    def check_halign(self, style: Style) -> str:
        tests = {'left': '<', 'justify': '<>', 'center': '=', 'right': '>'}
        for i, v in tests.items():
            if style['text-align'] == i:
                return v
        return ''

    def check_valign(self, style: Style) -> str:
        tests = {'top': '^', 'bottom': '~'}  # , 'middle':'-'}
        for i, v in tests.items():
            if style['vertical-align'] == i:
                return v
        return ''

    def check_padding(self, style: Style, stylizer: Stylizer) -> str:
        txt = ''
        left_padding_pts = 0
        left_margin_pts = 0

        def add(x: float | str, y: float | str) -> float:
            if isinstance(x, str):
                x = 0
            if isinstance(y, str):
                y = 0
            return x + y

        if 'padding-left' in style.cssdict() and style['padding-left'] != 'auto':
            left_padding_pts = unit_convert(style.paddingLeft, style.width, style.fontSize, stylizer.profile.dpi)
        if 'margin-left' in style.cssdict() and style['margin-left'] != 'auto':
            left_margin_pts = unit_convert(style.marginLeft, style.width, style.fontSize, stylizer.profile.dpi)
        left = add(left_margin_pts, left_padding_pts)
        emleft = min(round(left / stylizer.profile.fbase), self.MAX_EM)
        if emleft >= 1:
            txt += '(' * emleft
        right_padding_pts = 0
        right_margin_pts = 0
        if 'padding-right' in style.cssdict() and style['padding-right'] != 'auto':
            right_padding_pts = unit_convert(style.paddingRight, style.width, style.fontSize, stylizer.profile.dpi)
        if 'margin-right' in style.cssdict() and style['margin-right'] != 'auto':
            right_margin_pts = unit_convert(style.marginRight, style.width, style.fontSize, stylizer.profile.dpi)
        right = add(right_margin_pts, right_padding_pts)
        emright = min(round(right / stylizer.profile.fbase), self.MAX_EM)
        if emright >= 1:
            txt += ')' * emright

        return txt

    def check_id_tag(self, attribs: _Attrib) -> str:
        txt = ''
        if 'id' in attribs:
            txt = '(#' + attribs['id'] + ')'
            self.our_ids.append('#' + attribs['id'])
            self.id_no_text = '\xa0'
        return txt

    def build_block(self, tag: str, style: Style, attribs: _Attrib, stylizer: Stylizer) -> str:
        txt = '\n' + tag
        if self.opts.keep_links:
            txt += self.check_id_tag(attribs)
        txt += self.check_padding(style, stylizer)
        txt += self.check_halign(style)
        txt += self.check_styles(style)
        return txt

    def prepare_string_for_textile(self, txt: str) -> str:
        if self.in_code:
            return protect(txt)
        wrap = re.search(r'(\s([*&_+\-~@%|]|\?{2})\S)|(\S([*&_+\-~@%|]|\?{2})\s)', txt) is not None
        txt = escape_html(txt)
        txt = re.sub(r'^(\s*)(?=[(){\[<>=:])', rf'\1{TEXT_START}', txt)
        if not self.in_pre:
            txt = re.sub(r'\[(?=[0-9]+\])', rf'[{FOOTNOTE_GUARD}', txt)
        if wrap:
            txt = f' =={txt}== '
        return protect(txt)

    def prepare_tail(self, tail: str) -> str:
        if self.in_pre:
            return protect(tail)
        return self.prepare_string_for_textile(self.remove_newlines(tail))

    def pre_text(self, elem: _Element, stylizer: Stylizer) -> str:
        if not isinstance(elem.tag, str) or namespace(elem.tag) != XHTML_NS:
            return ''
        style = stylizer.style(elem)
        if style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden':
            return ''
        text = '\n' if barename(elem.tag) == 'br' else elem.text or ''
        return text + ''.join(self.pre_text(child, stylizer) + (child.tail or '') for child in elem)

    def raw_pre(self, elem: _Element, stylizer: Stylizer) -> str:
        """
        TXT Input decodes entities, and Textile escapes the contents of pre. blocks,
        so text that looks like an entity has to be written as raw HTML instead.
        Return an empty string if the block does not need this.
        """
        text = self.pre_text(elem, stylizer).replace('\r\n', '\n').rstrip()
        # pre. blocks end at a blank line, leaving the rest to be read as markup
        exposed = re.search(r'\n[ \t]*\n', text) is not None and escape_html(text) != text
        if xml_replace_entities(text) == text and not exposed:
            return ''
        # A blank line would end the raw block, so put some invisible markup on it
        text = re.sub(r'(?m)^([ \t]*)$', r'\1</notextile>  <notextile>', escape_html(text))
        return f'\n\n<pre><notextile>{protect(text)}</notextile></pre>\n\n'

    def open_styles(self, tag: str, style: Style, text: list[str], tags: list[str]) -> None:
        # Textile does not read markup in pre. blocks, and a <br> has no text to style
        if self.in_pre or tag in ('pre', 'br'):
            return
        if style['font-style'] == 'italic' or tag in ('i', 'em'):
            if tag not in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'cite'):
                if not self.style_italic:
                    text.append('[_')
                    tags.append('_]')
                    self.style_embed.append(text[-1])
                    self.style_italic = True
        if style['font-weight'] in ('bold', 'bolder') or tag in ('b', 'strong'):
            if tag not in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'th'):
                if not self.style_bold:
                    text.append('[*')
                    tags.append('*]')
                    self.style_embed.append(text[-1])
                    self.style_bold = True
        if style['text-decoration'] == 'underline' or tag in ('u', 'ins'):
            if tag != 'a':
                if not self.style_under:
                    text.append('[+')
                    tags.append('+]')
                    self.style_embed.append(text[-1])
                    self.style_under = True
        if style['text-decoration'] == 'line-through' or tag in ('strike', 'del', 's'):
            if not self.style_strike:
                text.append('[-')
                tags.append('-]')
                self.style_embed.append(text[-1])
                self.style_strike = True
        # In code, the text is literal
        if self.in_code or self.in_a_link or tag in UNCOLORED_TAGS or not (colors := self.check_styles(style)):
            return
        if tags and tag != 'span':
            text[-1] += colors
            self.style_embed[-1] = text[-1]
        else:
            self.open_span(colors, text, tags)

    def open_span(self, colors: str, text: list[str], tags: list[str]) -> None:
        text.append(SPAN_START + colors)
        tags.append(SPAN_END)
        self.style_embed.append(text[-1])

    def split_styled(self, text: str, num_styles: int) -> tuple[str, str, str]:
        """
        Textile does not allow white space next to the markers of a style. Split the text of an
        element that opened num_styles styles into the parts that go in front of the opening
        markers, between the markers and behind the closing ones. White space around line breaks
        is moved outside of the markers and lines with only white space get none.
        """
        # A <br> closes all open styles before the newline and opens them again after it
        closing, opening = line_break(self.style_embed)
        # The same for the styles of the ancestors only, which are open outside of this element
        outer_break = '\n'.join(line_break(self.style_embed[:-num_styles]))

        parts: list[tuple[str, str, str]] = []
        for line in text.split(f'{closing}\n{opening}'):
            match = re.fullmatch(r'(\s*)(.*?)(\s*)', line, flags=re.DOTALL)
            assert match is not None  # the pattern matches any text
            parts.append((match.group(1), match.group(2), match.group(3)))
        filled = [i for i, (before, core, after) in enumerate(parts) if core]
        if not filled:
            return outer_break.join(''.join(p) for p in parts), '', ''
        first, last = filled[0], filled[-1]

        leading = ''.join(''.join(p) + outer_break for p in parts[:first]) + parts[first][0]
        trailing = parts[last][2] + ''.join(outer_break + ''.join(p) for p in parts[last + 1 :])
        content, pending = parts[first][1], parts[first][2]
        for before, core, after in parts[first + 1 : last + 1]:
            if core:
                content += f'{closing}{pending}\n{before}{opening}{core}'
                pending = after
            else:
                pending += f'\n{before}'
        return leading, content, trailing

    def close_styles(self, tags: list[str]) -> None:
        for t in tags:
            if t == '*]':
                self.style_bold = False
            elif t == '_]':
                self.style_italic = False
            elif t == '+]':
                self.style_under = False
            elif t == '-]':
                self.style_strike = False
            elif t == SPAN_END:
                pass
            else:
                continue
            self.style_embed.pop()

    def style_text(self, tag: str, style: Style, content: str) -> list[str]:
        """Put the markers of the styles of an element around a piece of its text"""
        opening: list[str] = []
        closing: list[str] = []
        self.open_styles(tag, style, opening, closing)
        if not closing:
            return [content]
        leading, content, trailing = self.split_styled(content, len(closing))
        self.close_styles(closing)
        if not content:
            return [leading]
        return [leading, *opening, content, *reversed(closing), trailing]

    def one_line(self, content: str) -> str:
        """A row of a Textile table has to be on one line, with | only between its cells"""

        # Code is literal, so it cannot contain <br />
        content = re.sub(f'{CODE_START}([^{CODE_END}]*){CODE_END}', lambda m: m.group(1) if '\n' in m.group(1) else m.group(), content)
        content = re.sub(r'[ \t\r]*\n[ \t\r\n]*', '\n', content).strip(' \t\r\n')
        # Textile reads code before tables, so only the | outside of it splits cells
        parts = re.split(f'({CODE_START}[^{CODE_END}]*{CODE_END})', content)
        parts[::2] = [p.replace('|', LITERAL_PIPE) for p in parts[::2]]
        return ''.join(parts).replace('\n', '<br />')

    def dump_text(self, elem: _Element, stylizer: Stylizer, page: Manifest.Item | None = None) -> list[str]:
        """
        @elem: The element in the etree that we are working on.
        @stylizer: The style information attached to the element.
        """

        # We can only processes tags. If there isn't a tag return any text.
        if not isinstance(elem.tag, str) or namespace(elem.tag) != XHTML_NS:
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) == XHTML_NS and elem.tail:
                return [self.prepare_tail(elem.tail)]
            return ['']

        # Setup our variables.
        text = ['']
        style = stylizer.style(elem)
        tags = []
        tag = barename(elem.tag)
        attribs = elem.attrib
        table_start = 1  # where the caption of a table goes
        # The position of the start of a link in text and of its end in tags
        link: tuple[int, int] | None = None
        link_has_title = False
        # The position of the prefix of a pre. or bc. block in text
        pre_start: int | None = None
        code_block = False
        pre_end = '\n'

        # Ignore anything that is set to not be displayed.
        if style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden':
            if hasattr(elem, 'tail') and elem.tail:
                return [self.prepare_tail(elem.tail)]
            return ['']

        in_data_table = False
        if tag == 'caption':
            tag = 'div'  # Textile tables have no captions
        elif tag in TABLE_PARTS:
            in_data_table = is_data_table(elem)
            if not in_data_table:
                tag = 'div' if tag in ('td', 'th') else ''
        is_cell = in_data_table and tag in ('td', 'th')

        # Soft scene breaks.
        if not (self.in_cell or in_data_table) and 'margin-top' in style.cssdict() and style['margin-top'] != 'auto':
            ems = min(int(round(float(style.marginTop) / style.fontSize) - 1), self.MAX_EM)
            if ems >= 1:
                text.append('\n\n\xa0' * ems)

        if tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'div'):
            if tag == 'div':
                tag = 'p'
            # A block that writes no prefix of its own needs a span as its anchor
            anchor = ''
            if self.opts.keep_links and 'id' in attribs and (self.in_cell or starts_block(elem)):
                anchor = f'{SPAN_START}{self.check_id_tag(attribs)}{SPAN_END}'
                self.id_no_text = ''
            if self.in_cell:
                # A block in a cell can only be a line of its own
                text.append('\n')
                text.append(anchor)
                tags.append('\n')
            elif not starts_block(elem):
                text.append(self.build_block(tag, style, attribs, stylizer).replace('\n', '\n' + BLOCK_START))
                text.append('. ')
                tags.append('\n')
            else:
                text.append(anchor)
                if elem.getnext() is not None or (elem.tail or '').strip():
                    tags.append('\n')

        style_tags, style_start, num_styles = 0, 0, 0
        # Elements containing blocks are only styled around their own text
        styles_own_text = has_blocks(elem)
        is_anchor = tag == 'span' or (tag == 'a' and 'href' not in attribs)
        has_text = bool(''.join(elem.itertext()).strip())
        if tag not in PREFIXED_TAGS and not styles_own_text:
            style_tags, style_start = len(tags), len(text)
            opening: list[str] = []
            closing: list[str] = []
            self.open_styles(tag, style, opening, closing)
            text += opening
            tags += closing
            num_styles = len(tags) - style_tags
            if is_anchor and self.opts.keep_links and 'id' in attribs and has_text and not (self.in_code or self.in_pre or self.in_a_link):
                if SPAN_END not in closing:
                    self.open_span('', text, tags)
                    num_styles += 1
                text[-1] = SPAN_START + self.check_id_tag(attribs) + text[-1][1:]
                self.id_no_text = ''
        if tag == 'br':
            if self.in_pre or (self.in_code and not self.in_a_link):
                # Markers in code would be literal text
                text.append('\n')
            elif self.in_a_link:
                # Textile does not break lines in the text of a link, and styles around the
                # link cannot be closed inside it
                text.append(' ')
            else:
                text.append('\n'.join(line_break(self.style_embed)))
            tags.append('')
            self.remove_space_after_newline = True
        if tag == 'blockquote':
            text.append('\n' if self.in_cell else f'\n{BLOCK_START}bq. ')
            tags.append('\n')
        elif tag in ('abbr', 'acronym'):
            if txt := attribs.get('title'):
                text.append('')
                tags.append('(' + protect(txt) + ')')
        elif tag == 'sup':
            # Markup is literal in code
            literal = self.in_code or self.in_pre
            text.append('^' if literal else SCRIPT_START + '^')
            tags.append('^' if literal else SCRIPT_END)
        elif tag == 'sub':
            # Markup is literal in code
            literal = self.in_code or self.in_pre
            text.append('~' if literal else SCRIPT_START + '~')
            tags.append('~' if literal else SCRIPT_END)
        elif tag == 'code':
            # Markup is literal in pre
            if not (self.in_pre or self.in_code):
                text.append(CODE_START)
                tags.append(CODE_END)
                self.in_code = True
        elif tag == 'cite':
            text.append('??')
            tags.append('??')
        elif tag == 'hr':
            text.append('<hr />' if self.in_cell else '\n***')
            tags.append('\n')
        elif tag == 'pre' and not self.in_cell and (raw := self.raw_pre(elem, stylizer)):
            text.append(raw)
            if elem.tail:
                text.append(self.prepare_tail(elem.tail))
            return text
        elif tag == 'pre':
            self.in_pre = True
            if self.in_cell:
                text.append('\n')
            else:
                code_block = is_code_block(elem)
                pre_start = len(text)
                text.append(f'\n{BLOCK_START}{"bc" if code_block else "pre"}. ')
            tags.append('pre')
        elif tag == 'a':
            if self.opts.keep_links:
                if 'href' in attribs:
                    href = attribs['href']
                    if self.in_cell:
                        href = href.replace('|', '%7C')
                    link = len(text), len(tags)
                    text.append(LINK_START)
                    tags.append('a')
                    end = LITERAL_LINK_END if self.in_code or self.in_pre else LINK_END
                    tags.append('":' + (href if href.startswith('#') else protect(href)) + end)
                    self.our_links.append(href)
                    if 'title' in attribs:
                        tags.append('(' + protect(attribs['title']) + ')')
                    link_has_title = 'title' in attribs
                    self.in_a_link = True
        elif tag == 'img':
            if self.opts.keep_image_references and (src := attribs.get('src')):
                txt = '!' + self.check_halign(style)
                txt += self.check_valign(style)
                self.remove_space_after_newline = False
                txt += protect(src)
                text.append(txt)
                if 'alt' in attribs:
                    txt = attribs['alt']
                    if txt != '':
                        text.append('(' + protect(txt) + ')')
                tags.append('!')
            elif self.opts.keep_image_references or self.opts.use_alt_text_for_images:
                if alt := attribs.get('alt'):
                    text.append(self.prepare_string_for_textile(self.remove_newlines(alt)))
        elif tag in ('ol', 'ul'):
            self.list.append({'name': tag, 'num': 0})
            text.append('')
            tags.append(tag)
        elif tag == 'li':
            if self.list:
                li = self.list[-1]
            else:
                li = {'name': 'ul', 'num': 0}
            text.append('\n')
            if self.in_cell:
                li['num'] = int(li['num']) + 1
                text.append('\u2022 ' if li['name'] == 'ul' else f'{li["num"]}. ')
            elif li['name'] == 'ul':
                text.append('*' * len(self.list) + ' ')
            elif li['name'] == 'ol':
                text.append('#' * len(self.list) + ' ')
            tags.append('')
        elif tag == 'dl':
            text.append('\n')
            tags.append('')
        elif tag == 'dt':
            text.append('')
            tags.append('\n')
        elif tag == 'dd':
            text.append('    ')
            tags.append('')
        elif tag == 'dd':
            text.append('')
            tags.append('\n')
        elif tag == 'table':
            if next(elem.iterdescendants(XHTML('td'), XHTML('th')), None) is not None:
                txt = self.build_block(tag, style, attribs, stylizer) + '. \n'
                txt = '\n' if txt == '\ntable. \n' else txt
                table_start = len(text)
                text.append(txt.replace('\n', '\n' + BLOCK_START, 1))
                tags.append(TABLE_END)
        elif tag == 'tr':
            # Textile does not allow rows without cells
            if next(elem.iterchildren(XHTML('td'), XHTML('th')), None) is not None:
                txt = self.build_block('', style, attribs, stylizer)
                txt += '. '
                if txt != '\n. ':
                    txt = txt.replace('\n', '')
                    text.append(txt)
                tags.append('|\n')
        elif is_cell:
            text.append('|')
            txt = '_' if tag == 'th' else ''
            if 'colspan' in attribs:
                txt += '\\' + attribs['colspan']
            if 'rowspan' in attribs:
                txt += '/' + attribs['rowspan']
            if tag == 'td':
                txt += self.check_halign(style)
                txt += self.check_valign(style)
            if self.opts.keep_links:
                txt += self.check_id_tag(attribs)
                self.id_no_text = ''
            txt += self.check_styles(style)
            if txt != '':
                text.append(txt + '. ')
            tags.append('')
            self.in_cell = True
            cell_start, cell_prefix = len(text), txt
        elif tag == 'span':
            if style['font-variant'] == 'small-caps':
                if self.style_smallcap == False:  # ruff: ignore[true-false-comparison]
                    text.append('&')
                    tags.append('&')
                    self.style_smallcap = True

        if is_anchor and self.opts.keep_links and 'id' in attribs and not (has_text or self.in_code or self.in_pre or self.in_a_link):
            self.open_span('', text, tags)
            text[-1] += self.check_id_tag(attribs)
            self.id_no_text = ''

        if tag in PREFIXED_TAGS and not styles_own_text:
            style_tags, style_start = len(tags), len(text)
            opening: list[str] = []
            closing: list[str] = []
            self.open_styles(tag, style, opening, closing)
            text += opening
            tags += closing
            num_styles = len(tags) - style_tags

        if self.opts.keep_links and 'id' in attribs and not is_cell and not is_anchor:
            if tag not in ('body', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'span', *TABLE_PARTS):
                text.append(self.check_id_tag(attribs))

        if tag in ('sup', 'sub', 'cite') and not self.in_a_link:
            text.append(self.check_styles(style))

        content_start = len(text)
        # Where the text following the prefix of a block starts
        block_start = style_start if num_styles else content_start

        # Process tags that contain text.
        # White space between the parts of a table would end up in its rows
        between_cells = in_data_table and not is_cell
        # Nor is the white space around the <code> of a code block part of the code
        skip_space = between_cells or code_block
        if hasattr(elem, 'text') and elem.text and not (skip_space and not elem.text.strip(' \t\r\n')):
            txt = elem.text
            txt = protect(txt) if self.in_pre else self.prepare_string_for_textile(self.remove_newlines(txt))
            text += self.style_text(tag, style, txt) if styles_own_text else [txt]
            self.id_no_text = ''

        # Recurse down into tags within the tag we are in.
        for item in elem:
            parts = self.dump_text(item, stylizer)
            if item.tail and skip_space and not item.tail.strip(' \t\r\n'):
                del parts[-1]  # the tail is the last part
            elif styles_own_text and item.tail:
                parts[-1:] = self.style_text(tag, style, parts[-1])
            if between_cells and tag == 'table' and item.tag == XHTML('caption'):
                text.insert(table_start, ''.join(parts))
                table_start += 1
            else:
                text += parts

        if link is not None and not ''.join(text[content_start:]).strip(' \n'):
            # Textile does not recognise a link without text
            text[link[0]] = ''
            del tags[link[1] :]
            self.in_a_link = False

        if link is not None and self.in_a_link and not link_has_title and ''.join(text[content_start:]).rstrip().endswith(')'):
            text.append(EMPTY_SPAN)

        if pre_start is not None:
            # Textile requires the text to follow the prefix on the same line
            content = re.sub(r'^(?:[ \t\r]*\n)+', '', ''.join(text[content_start:]))
            text[content_start:] = [content]
            if not content.strip(' \t\r\n'):
                text[pre_start] = pre_end = ''  # Textile does not recognise an empty block

        # Close all open tags. The markers of the styles opened by this element are at
        # text[style_start:style_start + num_styles], their closing markers are at
        # tags[style_tags:style_tags + num_styles] and its content starts at content_start.
        trailing = ''
        if num_styles:
            leading, content, trailing = self.split_styled(''.join(text[content_start:]), num_styles)
            text.insert(style_start, leading)
            text[content_start + 1 :] = [content]
            if len(tags) - style_tags == num_styles and not ''.join(text[style_start + num_styles + 1 :]):
                # Nothing to put markers around
                del text[style_start + 1 :]
                self.close_styles(tags[style_tags:])
                del tags[style_tags:]
        if tag in ('p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'blockquote'):
            content = ''.join(text[block_start:])
            if not styles_own_text:
                # A line break at the start of a block would separate the text from its prefix
                content = content.lstrip(' \n')
            if tag in ('li', 'blockquote'):
                content = join_first_line(content, next(elem.iterdescendants(XHTML('ul'), XHTML('ol')), None) is not None)
                if not ANCHOR.sub('', content).strip(' \n'):
                    content = content.strip(' \n') + '\xa0'  # Textile does not recognise an empty block
            text[block_start:] = [content]
        tags.reverse()
        # The position of the last closing marker of a style, after reversing
        last_style = len(tags) - style_tags - 1
        for i, t in enumerate(tags):
            if t in ('pre', 'ul', 'ol', 'li', 'table'):
                if t == 'pre':
                    self.in_pre = False
                    text.append(pre_end)
                elif t in ('ul', 'ol'):
                    if self.list:
                        self.list.pop()
                    if not self.list:
                        text.append('\n')
            else:
                if t == 'a':
                    self.in_a_link = False
                    t = ''
                text.append(self.id_no_text)
                self.id_no_text = ''
                if t == '&':
                    self.style_smallcap = False
                elif t == CODE_END:
                    self.in_code = False
                self.close_styles([t])
                text.append(f'{t}')
                if i == last_style:
                    text.append(trailing)

        if is_cell:
            self.in_cell = False
            content = self.one_line(''.join(text[cell_start:]))
            if not cell_prefix and CELL_ATTRIBUTES.match(ANCHOR.sub('', content).lstrip(TEXT_START)):
                content = '. ' + content  # empty attributes, so that the text is kept
            text[cell_start:] = [content]

        # Soft scene breaks.
        if not (self.in_cell or in_data_table) and 'margin-bottom' in style.cssdict() and style['margin-bottom'] != 'auto':
            ems = min(round((float(style.marginBottom) / style.fontSize) - 1), self.MAX_EM)
            if ems >= 1:
                text.append('\n\n\xa0' * ems)

        # Add the text that is outside of the tag.
        if hasattr(elem, 'tail') and elem.tail:
            text.append(self.prepare_tail(elem.tail))

        return text
