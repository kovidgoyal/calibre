# License: GPLv3 Copyright: 2011, John Schember <john@nachtimwald.com>

"""
Transform OEB content into Textile formatted plain text
"""

import re
from functools import partial
from typing import TYPE_CHECKING

from lxml import etree

from calibre.ebooks.htmlz.oeb2html import OEB2HTML
from calibre.ebooks.oeb.base import XHTML, XHTML_NS, barename, namespace, rewrite_links
from calibre.ebooks.oeb.stylizer import Stylizer

if TYPE_CHECKING:
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import Manifest, OEBBook


# Elements that produce Markdown block structure. Emphasis cannot span these.
BLOCK_TAGS = frozenset(('h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'div', 'blockquote', 'pre', 'hr', 'ul', 'ol', 'li', 'table'))


def escape_entities(txt: str) -> str:
    # Text in a link target or title that looks like an entity
    return re.sub(r'&(?=#?\w+;)', '&amp;', txt)


# Longer numbers need list item contents to be indented by so much that
# python-markdown reads the indented text as code
MAX_LIST_NUMBER = 99999


def list_number(value: str | None, default: int) -> int:
    # Parse the number like browsers do, ignoring anything after the digits.
    # Markdown cannot express negative numbers.
    m = re.match(r'[ \t\n\f\r]*([-+]?[0-9]+)', value or '')
    ans = int(m.group(1)) if m else default
    return min(ans, MAX_LIST_NUMBER) if ans >= 0 else default


def has_balanced_parentheses(text: str) -> bool:
    depth = 0
    for char in text:
        depth += {'(': 1, ')': -1}.get(char, 0)
        if depth < 0:
            return False
    return depth == 0


def link_destination(url: str) -> str:
    # A backslash that is not followed by a letter or digit would act as an escape
    url = re.sub(r'\\(?![A-Za-z0-9])', r'\\\\', escape_entities(url))
    # A space or quote can start the title and an unmatched parenthesis can break
    # the destination
    quoted = '"' in url or ("'" in url and '(' in url)
    if ' ' in url or quoted or not has_balanced_parentheses(url):
        return '<' + url.replace('<', '%3C').replace('>', '%3E') + '>'
    return url


class MarkdownMLizer(OEB2HTML):
    def extract_content(self, oeb_book: OEBBook, opts: Values) -> str:
        self.log.info('Converting XHTML to Markdown formatted TXT...')
        self.opts = opts
        self.in_code = False
        self.in_pre = False
        self.list: list = []
        # Inside table cells, and links and headings containing blocks, where
        # block level syntax cannot be used
        self.in_inline = False
        self.in_heading = False
        # Whether a block has ended and no text has been output since
        self.after_block = False
        self.remove_space_after_newline = False
        self.base_hrefs = [item.href for item in oeb_book.spine]
        self.map_resources(oeb_book)

        # Whether bold/italic is wanted for the current text, and the emphasis
        # markers actually output and not yet closed, innermost last. Markers
        # are only opened or closed immediately before text, so they are never
        # empty, adjacent emphasized elements are merged and markers can be
        # kept away from whitespace. They are also closed at block boundaries
        # since Markdown emphasis cannot span blocks.
        self.style_bold = False
        self.style_italic = False
        self.open_emphasis: list[str] = []
        # The number of open markers that were opened outside the current link
        # and so must not be closed inside its link text
        self.emphasis_floor = 0
        # Inside headings and th cells, which are bold by default, bold
        # inherited from them is not marked up
        self.in_bold_block = False

        txt = self.mlize_spine(oeb_book)

        # Do some tidying up
        txt = self.tidy_up(txt)

        return txt

    def mlize_spine(self, oeb_book: OEBBook) -> str:
        output = ['']
        for item in oeb_book.spine:
            self.log.debug(f'Converting {item.href} to Markdown formatted TXT...')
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
            self.close_emphasis(output)
            output.append('\n\n')
        return ''.join(output)

    def tidy_up(self, text: str) -> str:
        # Remove blank space form beginning of paragraph.
        text = re.sub(r'(?msu)^[ ]{1,3}', '', text)
        # pre has 4 spaces. We trimmed 3 so anything with a space left is a pre.
        text = re.sub(r'(?msu)^[ ]', '    ', text)

        # Remove tabs that aren't at the beginning of a line
        new_text = []
        for l in text.splitlines():
            start = re.match(r'\t+', l)
            if start:
                start = start.group()
            else:
                start = ''
            l = l.replace('\t', '')
            new_text.append(start + l)
        text = '\n'.join(new_text)

        # Remove spaces from blank lines.
        text = re.sub(r'(?msu)^[ ]+$', '', text)

        # Reduce blank lines
        text = re.sub(r'(?msu)\n{7,}', '\n' * 6, text)

        # Remove blank lines at beginning and end of document.
        text = re.sub(r'^\s*\n', '', text)
        text = re.sub(r'\s*$', '\n\n', text)

        return text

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

    def finish_code_span(self, text: list[str], start: int) -> None:
        # Count backticks in the rendered span, as a run can cross inline elements.
        code = ''.join(text[start:])
        del text[start:]
        if not code:
            return
        # Open emphasis outside the code, but only if it has visible content.
        self.sync_emphasis(text)
        code = re.sub(r'\r\n|[\r\x85\u2028\u2029]', '\n', code)
        delimiter = '`' * (1 + max(map(len, re.findall(r'`+', code)), default=0))
        # Keep line breaks, unless a new line would end the span by being blank
        # or looking like the start of a block, or the delimiter would be read as
        # the start of a fenced block.
        if '\n' in code and (len(delimiter) > 2 or re.search(r'\n[ \t]*(?:$|[-+*_=#>~<\n]|\d+[.)])', code)):
            code = re.sub(r'[ \n]+', ' ', code)
        if code.startswith('`') or code.endswith('`') or (code.startswith(' ') and code.endswith(' ') and code.strip(' ')):
            code = f' {code} '
        # Adjacent delimiters would be read as a single run.
        if text and text[-1] and not text[-1].strip('`'):
            text.append('<!-- -->')
        text.extend((delimiter, code, delimiter))

    def prepare_string_for_markdown(self, txt: str) -> str:
        txt = re.sub(r'([\\`*_{}\[\]()#+!])', r'\\\1', txt)
        # Text that looks like an entity or a tag
        # The # of a numeric entity has been escaped above
        txt = re.sub(r'&(?=(?:\\#)?\w+;)', '&amp;', txt)
        txt = re.sub(r'<(?=[a-zA-Z/!?])', '&lt;', txt)
        return txt

    def escape_line_start(self, txt: str, follows_line: bool) -> str:
        # Text that would turn the previous line into a heading
        if follows_line and re.match(r'=+\s*$', txt):
            return '&#61;' + txt[1:]
        # Text that looks like a list item, a quote or a horizontal rule
        return re.sub(r'^(\d+(?=\.(?:\s|$))|(?=>|-(?:\s|[-\s]*$)))', r'\1\\', txt)

    def trailing_newlines(self, text: list[str]) -> int:
        ans = 0
        for x in reversed(text):
            content = x.rstrip()
            ans += x.count('\n', len(content))
            if content:
                return ans
        return ans + 2  # nothing has been output yet

    def start_block(self, text: list[str], txt: str = '') -> None:
        # Blocks are separated by a blank line
        self.emit_break(text, ('\n' if self.trailing_newlines(text) else '\n\n') + txt)
        self.after_block = False

    def has_blocks(self, elem: _Element) -> bool:
        return any(isinstance(x.tag, str) and barename(x.tag) in BLOCK_TAGS for x in elem.iterdescendants())

    def ensure_line_break(self, text: list[str]) -> None:
        # Blocks inside pre start and end lines, without adding blank lines
        for x in reversed(text):
            if x:
                if not x.endswith('\n'):
                    text.append('\n')
                break

    def start_text(self, text: list[str]) -> None:
        # Text that follows a block must not become a part of it
        if self.after_block and not self.in_pre and not self.in_inline and self.trailing_newlines(text) == 1:
            text.append('\n')
        self.after_block = False

    def indent_block(self, text: list[str], start: int, first: str, rest: str) -> None:
        # Prefix the lines of a block, whose contents were output from start
        content = ''.join(text[start:])
        del text[start:]
        lines = content.strip('\n').split('\n')
        lines = [((rest if i else first) + line if line.strip() or not i else rest.rstrip()) for i, line in enumerate(lines)]
        # More than two newlines are a scene break, which must be preserved
        leading = len(content) - len(content.lstrip('\n'))
        trailing = len(content) - len(content.rstrip('\n'))
        if leading > 2:
            text.append('\n' * (leading - 1))
        text.append('\n'.join(lines))
        if trailing:
            text.append('\n' * (trailing if trailing > 2 else 1))

    def indent_list_item(self, text: list[str], start: int, marker: str) -> None:
        output = ''.join(text[start:])
        content = output.lstrip('\n')
        leading = output[: len(output) - len(content)]
        # An empty line at the start of a quote would end the list item text
        content = content.removeprefix('>\n')
        # python-markdown does not recognize code, or a quote of more than one
        # line, on the same line as the marker. So start such items with an
        # empty comment.
        if content.startswith('    ') or (content.startswith('>') and '\n' in content.rstrip('\n')):
            content = '<!-- -->\n\n' + content
        text[start:] = [leading + content]
        # Code is indented relative to the column at which the text of the item
        # starts. Make that column 4, which is where the tab indenting the
        # following lines ends.
        if re.search(r'(?m)^ {4}', content):
            marker = marker.ljust(4)
        self.indent_block(text, start, marker, '\t' + ' ' * max(0, len(marker) - 4))

    def convert_text(self, txt: str) -> str:
        if self.in_pre:
            # Pre blocks that cannot be output as code must be escaped
            return self.prepare_string_for_markdown(txt) if self.in_inline else txt
        if self.in_code:
            return self.remove_newlines(txt)
        return self.prepare_string_for_markdown(self.remove_newlines(txt))

    def sync_emphasis(self, text: list[str]) -> None:
        # Make the open emphasis markers match the wanted emphasis. Emphasis
        # markers are literal text inside code, so nothing is done there.
        if self.in_pre or self.in_code:
            return
        wanted = {'*': self.style_italic, '**': self.style_bold}
        if unwanted := [m for m in self.open_emphasis[self.emphasis_floor :] if not wanted[m]]:
            self.close_emphasis(text, unwanted[0])
        for marker, want in wanted.items():
            if want and marker not in self.open_emphasis:
                text.append(marker)
                self.open_emphasis.append(marker)

    def close_emphasis(self, text: list[str], marker: str | None = None) -> None:
        """
        Close the open emphasis markers, innermost first, down to and including
        marker, or all of them if marker is None. Markers opened outside the
        current link are not closed. Markers that are still wanted are reopened
        before the next text. Closing markers must not be preceded by
        whitespace, so they are placed before any trailing whitespace.
        """
        closable = self.open_emphasis[self.emphasis_floor :]
        if not closable or (marker is not None and marker not in closable):
            return
        trailing: list[str] = []
        while text:
            stripped = text[-1].rstrip()
            if stripped == text[-1]:
                break
            trailing.append(text.pop()[len(stripped) :])
            if stripped:
                text.append(stripped)
                break
        while len(self.open_emphasis) > self.emphasis_floor:
            m = self.open_emphasis.pop()
            text.append(m)
            if m == marker:
                break
        text.extend(reversed(trailing))

    def emit(self, text: list[str], txt: str) -> None:
        # Output text, updating the emphasis markers after leading whitespace
        if not txt:
            return
        content = txt.lstrip()
        if content and not self.in_pre and not self.in_code:
            if leading := txt[: len(txt) - len(content)]:
                text.append(leading)
            self.start_text(text)
            if not self.in_inline and (newlines := self.trailing_newlines(text)):
                content = self.escape_line_start(content, newlines == 1)
            self.sync_emphasis(text)
            text.append(content)
        else:
            text.append(txt)

    def emit_break(self, text: list[str], txt: str) -> None:
        # Output text that starts or ends a block, emphasis cannot span it
        self.close_emphasis(text)
        text.append(txt)

    def is_hidden(self, elem: _Element, stylizer: Stylizer) -> bool:
        style = stylizer.style(elem)
        return style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden'

    def xhtml_children(self, elem: _Element, stylizer: Stylizer, *names: str) -> list[_Element]:
        wanted = {XHTML(name) for name in names}
        return [child for child in elem if child.tag in wanted and not self.is_hidden(child, stylizer)]

    def dump_table_cell(self, cell: _Element, stylizer: Stylizer) -> str:
        # Table cells must fit on a single line and literal pipes must be
        # escaped so they are not treated as cell separators. GFM handles \|
        # even inside code spans and links. Block level Markdown syntax cannot
        # be used inside cells, see the in_inline checks in dump_text().
        saved = self.remove_space_after_newline
        self.remove_space_after_newline = True
        try:
            parts = self.dump_text(cell, stylizer, with_tail=False)
            # Unlike the bold/italic flags, open markers are not restored, as
            # they must not continue past the end of the cell
            self.close_emphasis(parts)
            txt = ''.join(parts)
        finally:
            self.remove_space_after_newline = saved
        return re.sub(r'\s+', ' ', txt).strip().replace('|', r'\|')

    def dump_table(self, table: _Element, stylizer: Stylizer) -> str:
        """
        Render a table as a GitHub Flavored Markdown pipe table. Only a single
        header row is supported by the syntax, so it is used when the first row
        comes from thead or consists solely of th cells, otherwise an empty
        header row is output. Spanned cells are filled with empty cells to keep
        the columns aligned. Tables nested inside a table cell or a pre block
        cannot be represented and are flattened into the surrounding text.
        """

        def span(cell: _Element, name: str) -> int:
            # Like browsers, use the leading digits, falling back to the
            # default of 1 for missing or invalid values
            m = re.match(r'\s*(\d+)', cell.get(name, ''), flags=re.ASCII)
            return max(1, min(int(m.group(1)), 1000)) if m else 1

        def fill_spanned(row: list[str], spans: dict[int, int], upto: int) -> None:
            # Add empty cells up to upto and for columns covered by a rowspan
            # from a previous row
            while len(row) < upto or spans.get(len(row), 0) > 0:
                if spans.get(len(row), 0) > 0:
                    spans[len(row)] -= 1
                row.append('')

        flatten = self.in_inline or self.in_pre
        was_in_inline, self.in_inline = self.in_inline, True
        try:
            caption = ''
            # Row groups, rowspans do not extend past the end of their group
            head: list[_Element] = []
            body: list[list[_Element]] = []
            foot: list[list[_Element]] = []
            implicit_body: list[_Element] | None = None
            for child in self.xhtml_children(table, stylizer, 'caption', 'thead', 'tbody', 'tfoot', 'tr'):
                if child.tag == XHTML('tr'):
                    if implicit_body is None:
                        implicit_body = []
                        body.append(implicit_body)
                    implicit_body.append(child)
                    continue
                implicit_body = None
                if child.tag == XHTML('caption'):
                    caption = self.dump_table_cell(child, stylizer)
                elif child.tag == XHTML('thead') and not head:
                    head = self.xhtml_children(child, stylizer, 'tr')
                else:
                    (foot if child.tag == XHTML('tfoot') else body).append(self.xhtml_children(child, stylizer, 'tr'))

            rows: list[list[str]] = []
            first_row_is_header = bool(head)
            for group in [head] + body + foot:
                spans: dict[int, int] = {}  # column -> number of rows still covered by a rowspan
                for tr in group:
                    row: list[str] = []
                    cells = self.xhtml_children(tr, stylizer, 'td', 'th')
                    if not rows and not head:
                        first_row_is_header = bool(cells) and all(c.tag == XHTML('th') for c in cells)
                    for cell in cells:
                        fill_spanned(row, spans, len(row))
                        rowspan = span(cell, 'rowspan')
                        for c in range(span(cell, 'colspan')):
                            if rowspan > 1:
                                spans[len(row)] = rowspan - 1
                            row.append(self.dump_table_cell(cell, stylizer) if c == 0 else '')
                    fill_spanned(row, spans, max((col + 1 for col, n in spans.items() if n > 0), default=0))
                    rows.append(row)
        finally:
            self.in_inline = was_in_inline

        if flatten:
            return ' ' + ' '.join(filter(None, [caption] + [c for row in rows for c in row])) + ' '
        ncols = max(map(len, rows), default=0)
        out = ['\n']
        if caption:
            out.append(f'\n{caption}\n')
        if ncols:
            if not first_row_is_header:
                rows.insert(0, [])
            rows = [row + [''] * (ncols - len(row)) for row in rows]
            widths = [max(3, *(len(row[c]) for row in rows)) for c in range(ncols)]
            rows.insert(1, ['-' * w for w in widths])
            for row in rows:
                out.append('\n| ' + ' | '.join(cell.ljust(w) for cell, w in zip(row, widths)) + ' |')
        out.append('\n\n')
        return ''.join(out)

    def dump_text(
        self,
        elem: _Element,
        stylizer: Stylizer,
        page: Manifest.Item | None = None,
        *,
        with_tail: bool = True,
        out: list[str] | None = None,
    ) -> list[str]:
        """
        @elem: The element in the etree that we are working on.
        @stylizer: The style information attached to the element.
        @with_tail: Whether to include the text following the element.
        @out: The list to append the output to, a new list if None. This is
        returned. Descendants are written to the same list so that emphasis
        markers can be adjusted after the text they follow is output.
        """
        text: list[str] = [] if out is None else out

        # We can only processes tags. If there isn't a tag return any text.
        if not isinstance(elem.tag, str) or namespace(elem.tag) != XHTML_NS:
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) == XHTML_NS and elem.tail:
                self.emit(text, self.convert_text(elem.tail))
            return text

        # Setup our variables.
        saved_emphasis_floor: int | None = None
        block_start = 0
        marker = ''
        # Where the contents of a link or heading that must be joined into a
        # single line start
        line_start: int | None = None
        style = stylizer.style(elem)
        tags = []
        tag = barename(elem.tag)
        attribs = elem.attrib

        # Ignore anything that is set to not be displayed.
        if self.is_hidden(elem, stylizer):
            if with_tail and elem.tail:
                self.emit(text, self.convert_text(elem.tail))
            return text

        # Soft scene breaks.
        if 'margin-top' in style.cssdict() and style['margin-top'] != 'auto':
            ems = int(round(float(style.marginTop) / style.fontSize) - 1)
            if ems >= 1:
                self.emit_break(text, '\n\n' * ems)

        was_in_heading = self.in_heading
        if tag == 'table':
            self.emit_break(text, self.dump_table(elem, stylizer))
            if with_tail and elem.tail:
                self.emit(text, self.convert_text(elem.tail))
            return text
        # Block level elements. Inside table cells, block level syntax such as
        # headings, quotes, rules and list markers cannot be used.
        if tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'div'):
            h_tag = ''
            if tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6') and not self.in_inline:
                self.in_heading = True
                h_tag = '#' * int(tag[1]) + ' '
            if self.in_pre:
                self.ensure_line_break(text)
                tags.append('pre-line')
            else:
                self.start_block(text, h_tag)
                tags.append('\n')
            self.remove_space_after_newline = True

        if style['font-style'] == 'italic' or tag in ('i', 'em'):
            if tag not in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'cite'):
                if self.style_italic == False:  # ruff: ignore[true-false-comparison]
                    tags.append('*')
                    self.style_italic = True
        is_bold = style['font-weight'] in ('bold', 'bolder')
        bold_block_tags = ('th',) if self.in_inline else ('h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'th')
        was_in_bold_block = self.in_bold_block
        if tag in bold_block_tags:
            self.in_bold_block = is_bold
        elif self.in_bold_block and is_bold:
            # Bold that is only inherited from the heading/th is not marked up
            parent = elem.getparent()
            is_bold = parent is None or stylizer.style(parent)['font-weight'] not in ('bold', 'bolder')
        if is_bold or tag in ('b', 'strong'):
            # In table cells headings have no Markdown syntax, so use bold
            if tag not in bold_block_tags:
                if self.style_bold == False:  # ruff: ignore[true-false-comparison]
                    tags.append('**')
                    self.style_bold = True
        if tag == 'br':
            if self.in_pre:
                text.append('\n')
            else:
                # Headings must fit on a single line
                text.append(' ' if self.in_heading else '  \n')
                self.remove_space_after_newline = True
        if tag == 'blockquote' and not self.in_inline and not self.in_pre:
            self.start_block(text)
            block_start = len(text)
            tags.append('>')
        elif tag == 'code':
            if not self.in_pre and not self.in_code and str(elem.xpath('string()')) and not self.has_blocks(elem):
                self.start_text(text)
                block_start = len(text)
                tags.append('code')
                self.in_code = True
        elif tag == 'pre':
            if not self.in_pre:
                self.start_block(text)
                block_start = len(text)
                tags.append('pre')
                self.in_pre = True
        elif tag == 'hr' and not self.in_inline and not self.in_pre:
            self.start_block(text, '* * *')
            tags.append('\n')
        elif tag == 'a':
            # Only write links with absolute (external) urls and email links
            # as Markdown output does not preserve link destinations inside
            # the document.
            href = attribs.get('href', '')
            if self.opts.keep_links and ('://' in href or href.lower().startswith('mailto:')):
                title = ''
                if 'title' in attribs:
                    remove_space = self.remove_space_after_newline
                    # Quotes would end the title early in some Markdown parsers
                    title = ' "' + escape_entities(self.remove_newlines(attribs['title'])).replace('"', '&quot;') + '"'
                    self.remove_space_after_newline = remove_space
                if not self.in_inline and not self.in_pre and not self.in_heading and self.has_blocks(elem):
                    # The link as a whole is a block
                    self.start_block(text)
                    tags.append('\n')
                self.start_text(text)
                self.sync_emphasis(text)
                # Emphasis opened inside the link text must be closed inside it
                saved_emphasis_floor, self.emphasis_floor = self.emphasis_floor, len(self.open_emphasis)
                text.append('[')
                tags.append('](' + link_destination(href) + title + ')')
        elif tag == 'img':
            if self.opts.keep_image_references and (src := attribs.get('src')):
                alt = self.prepare_string_for_markdown(self.remove_newlines(attribs.get('alt', '')))
                self.emit(text, f'![{alt}]({link_destination(src)})')
            elif self.opts.keep_image_references or self.opts.use_alt_text_for_images:
                if alt := attribs.get('alt'):
                    self.emit(text, self.prepare_string_for_markdown(self.remove_newlines(alt)))
        elif tag in ('ol', 'ul'):
            tags.append(tag)
            if not self.list and not self.in_inline and not self.trailing_newlines(text):
                self.start_block(text)
            # Add the list to our lists of lists so we can track
            # nested lists.
            # num is the number of the previous item
            step, start = 1, 1
            if tag == 'ol' and 'reversed' in attribs:
                step, start = -1, len(self.xhtml_children(elem, stylizer, 'li'))
            self.list.append({'name': tag, 'num': list_number(attribs.get('start'), start) - step, 'step': step})
        elif tag == 'li' and (self.in_inline or self.in_pre):
            text.append('\n' if self.in_pre else ' ')
        elif tag == 'li':
            # Get the last list from our list of lists
            li: dict
            if self.list:
                li = self.list[-1]
            else:
                li = {'name': 'ul', 'num': 0}
            # Write the proper sign for ordered and unorded lists.
            marker = '+ '
            first = jump = False
            if li['name'] == 'ol':
                following = max(0, min(li['num'] + li['step'], MAX_LIST_NUMBER))
                number = list_number(attribs.get('value'), following)
                first = li.get('first', True)
                jump = not first and number != li['num'] + 1
                li['first'], li['num'] = False, number
                marker = str(number) + '. '
            # Add a new line to start the item
            if jump:
                # Markdown ignores all but the first number of a list, so a
                # new list is needed, which a comment separates from this one
                self.start_block(text, '<!-- -->')
                self.start_block(text)
            elif first and len(self.list) > 1 and li['num'] != 1:
                # Only a list numbered from 1 can start right after the text of
                # the item containing it, otherwise it is read as part of that text
                self.start_block(text)
            else:
                self.emit_break(text, '\n')
            self.after_block = False
            block_start = len(text)
            tags.append('li')
            self.remove_space_after_newline = True

        is_heading = tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6') and not self.in_inline
        was_in_inline = self.in_inline
        if (is_heading or saved_emphasis_floor is not None) and not self.in_pre and self.has_blocks(elem):
            self.in_inline = True
            line_start = len(text)

        # Process tags that contain text.
        if elem.text:
            self.emit(text, self.convert_text(elem.text))

        # Recurse down into tags within the tag we are in.
        for item in elem:
            if isinstance(item.tag, str) and barename(item.tag) in BLOCK_TAGS:
                # Close emphasis here rather than in the child, so that it
                # can be placed before trailing whitespace
                self.close_emphasis(text)
            self.dump_text(item, stylizer, out=text)

        if line_start is not None:
            self.close_emphasis(text)
            text[line_start:] = [re.sub(r'[ \t\r\n]+', ' ', ''.join(text[line_start:])).strip()]
            self.in_inline = was_in_inline

        # Close all open tags.
        tags.reverse()
        for t in tags:
            if t == 'pre':
                self.in_pre = False
                self.close_emphasis(text)
                if not self.in_inline:
                    text[block_start:] = [''.join(text[block_start:]).expandtabs()]
                    self.indent_block(text, block_start, '    ', '    ')
                    text.append('\n\n')
            elif t == 'pre-line':
                self.ensure_line_break(text)
            elif t == '>':
                self.emit_break(text, '\n')
                # Tabs are only allowed at the start of a line
                text[block_start:] = [''.join(text[block_start:]).expandtabs(4)]
                self.indent_block(text, block_start, '>\n> ' if text[block_start].startswith('\n') else '> ', '> ')
                self.after_block = True
            elif t in ('ul', 'ol'):
                if self.list:
                    self.list.pop()
                self.emit_break(text, '\n')
                self.after_block = True
            elif t == 'li':
                # Keep all the contents of the item inside it
                self.close_emphasis(text)
                self.indent_list_item(text, block_start, marker)
                if '\n\n' in text[-1] and self.trailing_newlines(text) < 1:
                    text.append('\n')
            elif t == '**':
                # The marker is closed before the next text, see sync_emphasis()
                self.style_bold = False
            elif t == '*':
                self.style_italic = False
            elif t == '\n':
                self.emit_break(text, t)
                self.after_block = True
            elif t == 'code':
                self.in_code = False
                self.finish_code_span(text, block_start)
            else:
                if saved_emphasis_floor is not None and t.startswith(']('):
                    self.close_emphasis(text)
                    self.emphasis_floor = saved_emphasis_floor
                text.append(t)
        if tag in BLOCK_TAGS:
            self.close_emphasis(text)

        # Soft scene breaks.
        if 'margin-bottom' in style.cssdict() and style['margin-bottom'] != 'auto':
            ems = round((float(style.marginBottom) / style.fontSize) - 1)
            if ems >= 1:
                self.emit_break(text, '\n\n' * ems)

        self.in_bold_block = was_in_bold_block
        self.in_heading = was_in_heading

        # Add the text that is outside of the tag.
        if with_tail and elem.tail:
            self.emit(text, self.convert_text(elem.tail))

        return text
