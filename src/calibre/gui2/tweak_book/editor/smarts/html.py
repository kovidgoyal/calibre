#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

import re
import sys
from contextlib import contextmanager
from itertools import chain
from operator import itemgetter
from typing import TYPE_CHECKING, cast

from kgcss import parse_style
from qt.core import Qt, QTextCursor, QTextEdit

from calibre import prepare_string_for_xml, xml_entity_to_unicode
from calibre.ebooks.oeb.polish.container import OEB_DOCS
from calibre.ebooks.oeb.polish.utils import BLOCK_TAG_NAMES
from calibre.gui2 import error_dialog
from calibre.gui2.tweak_book import current_container, tprefs
from calibre.gui2.tweak_book.editor.smarts import NullSmarts
from calibre.gui2.tweak_book.editor.smarts.utils import (
    expand_tabs,
    get_leading_whitespace_on_block,
    get_text_after_cursor,
    get_text_before_cursor,
    no_modifiers,
    smart_backspace,
    smart_home,
    smart_tab,
)
from calibre.gui2.tweak_book.editor.syntax.html import ATTR_END, ATTR_NAME, ATTR_START, ATTR_VALUE, HTMLUserData
from calibre.utils.icu import utf16_length
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from kgcss import DeclarationBlock
    from qt.core import QKeyEvent, QTextBlock

    from calibre.gui2.tweak_book.editor.smarts import CompletionData
    from calibre.gui2.tweak_book.editor.syntax.base import SyntaxHighlighter
    from calibre.gui2.tweak_book.editor.syntax.html import Attr, TagEnd, TagStart
    from calibre.gui2.tweak_book.editor.text import TextEdit
    from calibre.gui2.tweak_book.editor.widget import Editor as TextEditor
    from calibre.gui2.tweak_book.search import RegexPattern

    Boundary = TagStart | TagEnd

get_offset = itemgetter(0)
PARAGRAPH_SEPARATOR = '\u2029'
DEFAULT_LINK_TEMPLATE = '<a href="_TARGET_">_TEXT_</a>'


class Tag:
    def __init__(self, start_block: QTextBlock, tag_start: TagStart, end_block: QTextBlock, tag_end: Boundary, self_closing: bool = False) -> None:
        self.start_block, self.end_block = start_block, end_block
        self.start_offset, self.end_offset = tag_start.offset, tag_end.offset
        tag = tag_start.name
        if tag_start.prefix:
            tag = tag_start.prefix + ':' + tag
        self.name = tag
        self.self_closing = self_closing

    def __repr__(self) -> str:
        return (
            f'<{self.name} start_block={self.start_block.blockNumber()} start_offset={self.start_offset} '
            f'end_block={self.end_block.blockNumber()} end_offset={self.end_offset} self_closing={self.self_closing}>'
        )

    __str__ = __repr__


def next_tag_boundary(block: QTextBlock, offset: int, forward: bool = True, max_lines: int = 10000) -> tuple[QTextBlock, Boundary] | tuple[None, None]:
    while block.isValid() and max_lines > 0:
        ud = block.userData()
        if isinstance(ud, HTMLUserData):
            tags = sorted(ud.tags, key=get_offset, reverse=not forward)
            for boundary in tags:
                if forward and boundary[0] > offset:
                    return block, boundary
                if not forward and boundary[0] < offset:
                    return block, boundary
        block = block.next() if forward else block.previous()
        offset = -1 if forward else sys.maxsize
        max_lines -= 1
    return None, None


def next_attr_boundary(block: QTextBlock, offset: int, forward: bool = True) -> tuple[QTextBlock, Attr] | tuple[None, None]:
    while block.isValid():
        ud = block.userData()
        if isinstance(ud, HTMLUserData):
            attributes = sorted(ud.attributes, key=get_offset, reverse=not forward)
            for boundary in attributes:
                if forward and boundary[0] >= offset:
                    return block, boundary
                if not forward and boundary[0] <= offset:
                    return block, boundary
        block = block.next() if forward else block.previous()
        offset = -1 if forward else sys.maxsize
    return None, None


def find_closest_containing_tag(block: QTextBlock, offset: int, max_tags: int = sys.maxsize) -> Tag | None:
    """Find the closest containing tag. To find it, we search for the first
    opening tag that does not have a matching closing tag before the specified
    position. Search through at most max_tags."""

    def prev_tag_boundary(b: QTextBlock, o: int) -> tuple[QTextBlock, Boundary] | tuple[None, None]:
        return next_tag_boundary(b, o, forward=False)

    pblock, boundary = prev_tag_boundary(block, offset)
    if pblock is None or boundary is None:
        return None
    block = pblock
    if boundary.is_start:
        # We are inside a tag already
        if boundary.closing:
            return find_closest_containing_tag(block, boundary.offset)
        eblock, eboundary = next_tag_boundary(block, boundary.offset)
        if eblock is None or eboundary is None or eboundary.is_start:
            return None
        if eboundary.self_closing:
            return Tag(block, boundary, eblock, eboundary, self_closing=True)
        return find_closest_containing_tag(eblock, eboundary.offset + 1)
    stack: list[tuple[str | None, str | None]] = []
    tag_end: Boundary | None = boundary
    while pblock is not None and tag_end is not None and max_tags > 0:
        sblock, tag_start = prev_tag_boundary(pblock, tag_end.offset)
        if sblock is None or tag_start is None or not tag_start.is_start:
            break
        if tag_start.closing:  # A closing tag of the form </a>
            stack.append((tag_start.prefix, tag_start.name))
        elif cast('TagEnd', tag_end).self_closing:  # A self closing tag of the form <a/>
            pass  # Ignore it
        else:  # An opening tag, hurray
            try:
                prefix, name = stack.pop()
            except IndexError:
                prefix = name = None
            if (prefix, name) != (tag_start.prefix, tag_start.name):
                # Either we have an unbalanced opening tag or a syntax error, in
                # either case terminate
                return Tag(sblock, tag_start, pblock, tag_end)
        pblock, tag_end = prev_tag_boundary(sblock, tag_start.offset)
        max_tags -= 1
    return None  # Could not find a containing tag


def find_tag_definition(block: QTextBlock, offset: int) -> tuple[str, bool] | tuple[None, bool]:
    """Return the <tag | > definition, if any that (block, offset) is inside."""
    boundary = next_tag_boundary(block, offset, forward=False)[1]
    if not boundary or not boundary.is_start:
        return None, False
    tag_start = boundary
    closing = tag_start.closing
    tag = tag_start.name
    if tag_start.prefix:
        tag = tag_start.prefix + ':' + tag
    return tag, closing


def find_containing_attribute(block: QTextBlock, offset: int) -> str | None:
    ablock, boundary = next_attr_boundary(block, offset, forward=False)
    if ablock is None or boundary is None:
        return None
    if boundary.type is ATTR_NAME or boundary.data is ATTR_END:
        return None  # offset is not inside an attribute value
    ablock, boundary = next_attr_boundary(ablock, boundary.offset - 1, forward=False)
    if ablock is not None and boundary is not None and boundary.type == ATTR_NAME and isinstance(boundary.data, str):
        return boundary.data
    return None


def find_attribute_in_tag(block: QTextBlock, offset: int, attr_name: str) -> tuple[QTextBlock, int] | tuple[None, None]:
    "Return the start of the attribute value as block, offset or None, None if attribute not found"
    end_block, boundary = next_tag_boundary(block, offset)
    if end_block is None or boundary is None or boundary.is_start:
        return None, None
    end_offset = boundary.offset
    end_pos = (end_block.blockNumber(), end_offset)
    current_block: QTextBlock | None = block
    current_offset = offset
    found_attr = False
    while current_block is not None:
        current_block, attr = next_attr_boundary(current_block, current_offset)
        if current_block is None or attr is None or (current_block.blockNumber(), attr.offset) > end_pos:
            return None, None
        current_offset = attr.offset
        if found_attr:
            if attr.type is not ATTR_VALUE or attr.data is not ATTR_START:
                return None, None
            return current_block, current_offset
        else:
            if attr.type is ATTR_NAME and isinstance(attr.data, str) and attr.data.lower() == attr_name.lower():
                found_attr = True
            current_offset += 1


def find_end_of_attribute(block: QTextBlock, offset: int) -> tuple[QTextBlock, int] | tuple[None, None]:
    "Find the end of an attribute that occurs somewhere after the position specified by (block, offset)"
    ablock, boundary = next_attr_boundary(block, offset)
    if ablock is None or boundary is None:
        return None, None
    if boundary.type is not ATTR_VALUE or boundary.data is not ATTR_END:
        return None, None
    return ablock, boundary.offset


def find_closing_tag(tag: Tag, max_tags: int = sys.maxsize) -> Tag | None:
    """Find the closing tag corresponding to the specified tag. To find it we
    search for the first closing tag after the specified tag that does not
    match a previous opening tag. Search through at most max_tags."""
    if tag.self_closing:
        return None
    stack: list[tuple[str | None, str | None]] = []
    block, offset = tag.end_block, tag.end_offset
    while block.isValid() and max_tags > 0:
        nblock, tag_start = next_tag_boundary(block, offset)
        if nblock is None or tag_start is None or not tag_start.is_start:
            break
        block = nblock
        endblock, tag_end = next_tag_boundary(block, tag_start.offset)
        if endblock is None or tag_end is None or tag_end.is_start:
            break
        if tag_start.closing:
            try:
                prefix, name = stack.pop()
            except IndexError:
                prefix = name = None
            if (prefix, name) != (tag_start.prefix, tag_start.name):
                return Tag(block, tag_start, endblock, tag_end)
        elif tag_end.self_closing:
            pass
        else:
            stack.append((tag_start.prefix, tag_start.name))
        block, offset = endblock, tag_end.offset
        max_tags -= 1
    return None


def select_tag(cursor: QTextCursor, tag: Tag) -> str:
    cursor.setPosition(tag.start_block.position() + tag.start_offset)
    cursor.setPosition(tag.end_block.position() + tag.end_offset + 1, QTextCursor.MoveMode.KeepAnchor)
    return cursor.selectedText().replace(PARAGRAPH_SEPARATOR, '\n').rstrip('\0')


@contextmanager
def edit_block(cursor: QTextCursor) -> Generator[None]:
    cursor.beginEditBlock()
    try:
        yield
    finally:
        cursor.endEditBlock()


def rename_tag(cursor: QTextCursor, opening_tag: Tag, closing_tag: Tag, new_name: str, insert: bool = False) -> None:
    with edit_block(cursor):
        text = select_tag(cursor, closing_tag)
        if insert:
            text = f'</{new_name}>{text}'
        else:
            text = re.sub(r'^<\s*/\s*[a-zA-Z0-9]+', f'</{new_name}', text)
        cursor.insertText(text)
        text = select_tag(cursor, opening_tag)
        if insert:
            text += f'<{new_name}>'
        else:
            text = re.sub(r'^<\s*[a-zA-Z0-9]+', f'<{new_name}', text)
        cursor.insertText(text)


def split_tag(cursor: QTextCursor, opening_tag: Tag, closing_tag: Tag) -> None:
    pos = cursor.position()
    with edit_block(cursor):
        open_text = select_tag(cursor, opening_tag)
        open_text = re.sub(r'''\bid\s*=\s*['"].*?['"]''', '', open_text)
        open_text = re.sub(r'\s+', ' ', open_text)
        m = re.search(r'<\s*(\S+)', open_text)
        assert m is not None
        tag_name = m.group(1).lower()
        is_block = tag_name in BLOCK_TAG_NAMES
        prefix = ''
        if is_block:
            cursor.setPosition(cursor.anchor())
            cursor.movePosition(QTextCursor.MoveOperation.StartOfLine, QTextCursor.MoveMode.KeepAnchor)
            x = cursor.selectedText()
            if x and not x.strip():
                prefix = PARAGRAPH_SEPARATOR + x
        close_text = select_tag(cursor, closing_tag)
        cursor.setPosition(pos)
        cursor.insertText(f'{close_text}{prefix}{open_text}')


def ensure_not_within_tag_definition(cursor: QTextCursor, forward: bool = True) -> bool:
    """Ensure the cursor is not inside a tag definition <>. Returns True iff the cursor was moved."""
    block, offset = cursor.block(), cursor.positionInBlock()
    b, boundary = next_tag_boundary(block, offset, forward=False)
    if b is None or boundary is None:
        return False
    if boundary.is_start:
        # We are inside a tag
        if forward:
            nblock, nboundary = next_tag_boundary(block, max(0, offset - 1))
            if nblock is not None and nboundary is not None:
                cursor.setPosition(nblock.position() + nboundary.offset + 1)
                return True
        else:
            cursor.setPosition(b.position() + boundary.offset)
            return True

    return False


def find_closest_containing_block_tag(block: QTextBlock, offset: int, block_tag_names: frozenset[str] = BLOCK_TAG_NAMES) -> Tag | None:
    while True:
        tag = find_closest_containing_tag(block, offset)
        if tag is None:
            break
        if tag.name in block_tag_names:
            return tag
        block, offset = tag.start_block, tag.start_offset


def set_style_property(tag: Tag, property_name: str, value: str, editor: TextEdit) -> int | None:
    """
    Set a style property, i.e. a CSS property inside the style attribute of the tag.
    Any existing style attribute is updated or a new attribute is inserted.
    """
    block, offset = find_attribute_in_tag(tag.start_block, tag.start_offset + 1, 'style')
    c = editor.textCursor()

    def css(d: DeclarationBlock) -> str:
        # Safe inside a double quoted attribute
        return d.to_css(single_line=True)

    if block is None or offset is None:
        d = parse_style('')
        d.set(property_name, value)
        c.setPosition(tag.end_block.position() + tag.end_offset)
        c.insertText(f' style="{css(d)}"')
    else:
        c.setPosition(block.position() + offset - 1)
        end_block, end_offset = find_end_of_attribute(block, offset + 1)
        if end_block is None or end_offset is None:
            return error_dialog(
                editor,
                _('Invalid markup'),
                _('The current block tag has an existing unclosed style attribute. Run the Fix HTML tool first.'),
                show=True,
            )
        c.setPosition(end_block.position() + end_offset, QTextCursor.MoveMode.KeepAnchor)
        d = parse_style(editor.selected_text_from_cursor(c)[1:-1])
        d.set(property_name, value)
        c.insertText(f'"{css(d)}"')


# The longest named HTML entity is &CounterClockwiseContourIntegral; with 31 characters in its name
MAX_ENTITY_NAME_LENGTH = 31
entity_pat = re.compile(r'&(#{0,1}[a-zA-Z0-9]{1,' + str(MAX_ENTITY_NAME_LENGTH) + '});$')


class Smarts(NullSmarts):
    regexps_compiled: bool
    tag_pat: re.Pattern[str]
    closing_tag_pat: re.Pattern[str]
    closing_pat: re.Pattern[str]
    self_closing_pat: re.Pattern[str]
    complete_attr_pat: re.Pattern[str]

    def __init__(self, *args: TextEdit, **kwargs: TextEdit) -> None:
        if not hasattr(Smarts, 'regexps_compiled'):
            Smarts.regexps_compiled = True
            Smarts.tag_pat = re.compile(r'<[^>]+>')
            Smarts.closing_tag_pat = re.compile(r'<\s*/[^>]+>')
            Smarts.closing_pat = re.compile(r'<\s*/')
            Smarts.self_closing_pat = re.compile(r'/\s*>')
            Smarts.complete_attr_pat = re.compile(r'''([a-zA-Z0-9_-]+)\s*=\s*(?:'([^']*)|"([^"]*))$''')
        NullSmarts.__init__(self, *args, **kwargs)
        self.last_matched_tag: Tag | None = None
        self.last_matched_closing_tag: Tag | None = None

    def get_extra_selections(self, editor: TextEdit) -> Sequence[QTextEdit.ExtraSelection]:
        ans = []

        def add_tag(tag: Tag) -> None:
            a = QTextEdit.ExtraSelection()
            a.cursor, a.format = editor.textCursor(), editor.match_paren_format
            (
                a.cursor.setPosition(tag.start_block.position()),
                a.cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor),
            )
            text = str(a.cursor.selectedText())
            start_pos = utf16_length(text[: tag.start_offset])
            (
                a.cursor.setPosition(tag.end_block.position()),
                a.cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor),
            )
            text = str(a.cursor.selectedText())
            end_pos = utf16_length(text[: tag.end_offset + 1])
            a.cursor.setPosition(tag.start_block.position() + start_pos)
            a.cursor.setPosition(tag.end_block.position() + end_pos, QTextCursor.MoveMode.KeepAnchor)
            ans.append(a)

        c = editor.textCursor()
        block, offset = c.block(), c.positionInBlock()
        tag = self.last_matched_tag = find_closest_containing_tag(block, offset, max_tags=2000)
        self.last_matched_closing_tag = None
        if tag is not None:
            add_tag(tag)
            tag = self.last_matched_closing_tag = find_closing_tag(tag, max_tags=4000)
            if tag is not None:
                add_tag(tag)
        return ans

    def jump_to_enclosing_tag(self, editor: TextEdit, start: bool = True) -> bool:
        editor.highlighter.join()
        tag = self.last_matched_tag if start else self.last_matched_closing_tag
        if tag is None:
            return False
        c = editor.textCursor()
        c.setPosition(tag.start_block.position() + tag.start_offset + (1 if start else 2))
        editor.setTextCursor(c)
        return True

    def select_tag_contents(self, editor: TextEdit) -> bool:
        editor.highlighter.join()
        start = self.last_matched_tag
        end = self.last_matched_closing_tag
        if start is None or end is None:
            return False
        c = editor.textCursor()
        c.setPosition(start.start_block.position() + start.end_offset + 1)
        c.setPosition(end.start_block.position() + end.start_offset, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(c)
        return True

    def remove_tag(self, editor: TextEdit) -> None:
        editor.highlighter.join()
        if not self.last_matched_closing_tag and not self.last_matched_tag:
            return
        c = editor.textCursor()
        c.beginEditBlock()

        def erase_tag(tag: Tag) -> None:
            c.setPosition(tag.start_block.position() + tag.start_offset)
            c.setPosition(tag.end_block.position() + tag.end_offset + 1, QTextCursor.MoveMode.KeepAnchor)
            c.removeSelectedText()

        if self.last_matched_closing_tag:
            erase_tag(self.last_matched_closing_tag)
        if self.last_matched_tag:
            erase_tag(self.last_matched_tag)
        c.endEditBlock()
        self.last_matched_tag = self.last_matched_closing_tag = None

    def rename_block_tag(self, editor: TextEdit, new_name: str) -> int | None:
        editor.highlighter.join()
        c = editor.textCursor()
        block, offset = c.block(), c.positionInBlock()
        tag = find_closest_containing_block_tag(block, offset)

        if tag is not None:
            if tag.name == 'body':
                ntag = find_closest_containing_block_tag(block, offset + 1)
                if ntag is not None and ntag.name != 'body':
                    tag = ntag
                elif offset > 0:
                    ntag = find_closest_containing_block_tag(block, offset - 1)
                    if ntag is not None and ntag.name != 'body':
                        tag = ntag
            closing_tag = find_closing_tag(tag)
            if closing_tag is None:
                return error_dialog(
                    editor,
                    _('Invalid HTML'),
                    _('There is an unclosed %s tag. You should run the Fix HTML tool before trying to rename tags.') % tag.name,
                    show=True,
                )
            rename_tag(c, tag, closing_tag, new_name, insert=tag.name in {'body', 'td', 'th', 'li'})
        else:
            return error_dialog(editor, _('No tag found'), _('No suitable block level tag was found to rename'), show=True)

    def split_tag(self, editor: TextEdit) -> int | None:
        editor.highlighter.join()
        c = editor.textCursor()
        block, offset = c.block(), c.positionInBlock()
        tag, closing = find_tag_definition(block, offset)
        if tag is not None:
            return error_dialog(editor, _('Cursor inside tag'), _('Cannot split as the cursor is inside the tag definition'), show=True)
        tag = find_closest_containing_tag(block, offset)
        if tag is None:
            return error_dialog(editor, _('No tag found'), _('No suitable tag was found to split'), show=True)
        closing_tag = find_closing_tag(tag)
        if closing_tag is None:
            return error_dialog(
                editor,
                _('Invalid HTML'),
                _('There is an unclosed %s tag. You should run the Fix HTML tool before trying to split tags.') % tag.name,
                show=True,
            )
        split_tag(c, tag, closing_tag)

    def get_smart_selection(self, editor: TextEdit, update: bool = True) -> str:
        editor.highlighter.join()
        cursor = editor.textCursor()
        if not cursor.hasSelection():
            return ''
        left = min(cursor.anchor(), cursor.position())
        right = max(cursor.anchor(), cursor.position())

        cursor.setPosition(left)
        ensure_not_within_tag_definition(cursor)
        left = cursor.position()

        cursor.setPosition(right)
        ensure_not_within_tag_definition(cursor, forward=False)
        right = cursor.position()

        cursor.setPosition(left), cursor.setPosition(right, QTextCursor.MoveMode.KeepAnchor)
        if update:
            editor.setTextCursor(cursor)
        return editor.selected_text_from_cursor(cursor)

    def insert_hyperlink(self, editor: TextEdit, target: str, text: str, template: str | None = None) -> None:
        template = template or DEFAULT_LINK_TEMPLATE
        template = template.replace('_TARGET_', prepare_string_for_xml(target, True))
        offset = template.find('_TEXT_')
        template = template.replace('_TEXT_', text or '')
        editor.highlighter.join()
        c = editor.textCursor()
        c.beginEditBlock()
        if c.hasSelection():
            c.insertText('')  # delete any existing selected text
        ensure_not_within_tag_definition(c)
        p = c.position() + offset
        c.insertText(template)
        c.setPosition(p)  # ensure cursor is positioned inside the newly created tag
        editor.setTextCursor(c)
        c.endEditBlock()

    def insert_tag(self, editor: TextEdit, name: str) -> None:
        m = re.match(r'[a-zA-Z0-9:-]+', name)
        cname = name if m is None else m.group()
        self.surround_with_custom_tag(editor, f'<{name}>', f'</{cname}>')

    def surround_with_custom_tag(self, editor: TextEdit, opent: str, close: str) -> None:
        editor.highlighter.join()
        text = self.get_smart_selection(editor, update=True)
        c = editor.textCursor()
        pos = min(c.position(), c.anchor())
        sellen = abs(c.position() - c.anchor())
        c.insertText(f'{opent}{text}{close}')
        c.setPosition(pos + len(opent))
        c.setPosition(c.position() + sellen, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(c)

    def verify_for_spellcheck(self, cursor: QTextCursor, highlighter: SyntaxHighlighter) -> bool:
        # Return True iff the cursor is in a location where spelling is
        # checked (inside a tag or inside a checked attribute)
        highlighter.join()
        block = cursor.block()
        start_pos = cursor.anchor() - block.position()
        end_pos = cursor.position() - block.position()
        start_tag, closing = find_tag_definition(block, start_pos)
        if closing:
            return False
        end_tag, closing = find_tag_definition(block, end_pos)
        if closing:
            return False
        if start_tag is None and end_tag is None:
            # We are in normal text, check that the containing tag is
            # allowed for spell checking.
            tag = find_closest_containing_tag(block, start_pos)
            if tag is not None and highlighter.tag_ok_for_spell(tag.name.split(':')[-1]):
                return True
        if start_tag != end_tag:
            return False

        # Now we check if we are in an allowed attribute
        sa = find_containing_attribute(block, start_pos)
        ea = find_containing_attribute(block, end_pos)

        if sa == ea and sa in highlighter.spell_attributes:
            return True

        return False

    def cursor_position_with_sourceline(
        self, cursor: QTextCursor, for_position_sync: bool = True, use_matched_tag: bool = True
    ) -> tuple[int, list[str]] | tuple[None, None]:
        """Return the tag just before the current cursor as a source line
        number and a list of tags defined on that line up to and including the
        containing tag. If ``for_position_sync`` is False then the tag
        *containing* the cursor is returned instead of the tag just before the
        cursor. Note that finding the containing tag is expensive, so
        use with care. As an optimization, the last tag matched by
        get_extra_selections is used, unless use_matched_tag is False."""
        block, offset = cursor.block(), cursor.positionInBlock()
        if for_position_sync:
            nblock, boundary = next_tag_boundary(block, offset, forward=False)
            if boundary is None:
                return None, None
            if boundary.is_start:
                # We are inside a tag, use this tag
                start_block, start_offset = nblock, boundary.offset
            else:
                start_block = None
                while start_block is None and block.isValid():
                    ud = block.userData()
                    if isinstance(ud, HTMLUserData):
                        for boundary in reversed(ud.tags):
                            if boundary.is_start and not boundary.closing and boundary.offset <= offset:
                                start_block, start_offset = block, boundary.offset
                                break
                    block, offset = block.previous(), sys.maxsize
            end_block = None
            if start_block is not None:
                end_block, boundary = next_tag_boundary(start_block, start_offset)
                if boundary is None or boundary.is_start:
                    return None, None
        else:
            tag = None
            if use_matched_tag:
                tag = self.last_matched_tag
            if tag is None:
                tag = find_closest_containing_tag(block, offset, max_tags=2000)
            if tag is None:
                return None, None
            start_block, start_offset, end_block = tag.start_block, tag.start_offset, tag.end_block
        if start_block is None or end_block is None:
            return None, None
        sourceline = end_block.blockNumber() + 1  # blockNumber() is zero based
        ud = start_block.userData()
        if not isinstance(ud, HTMLUserData):
            return None, None
        tags = [t.name for t in ud.tags if (t.is_start and not t.closing and t.offset <= start_offset)]
        if start_block.blockNumber() != end_block.blockNumber():
            # Multiline opening tag, it must be the first tag on the line with the closing >
            del tags[:-1]
        return sourceline, tags

    def goto_sourceline(self, editor: TextEdit, sourceline: int | None, tags: list[str], attribute: str | None = None) -> bool:
        """Move the cursor to the tag identified by sourceline and tags (a
        list of tags names on the specified line). If attribute is specified
        the cursor will be placed at the start of the attribute value."""
        found_tag = False
        if sourceline is None:
            return found_tag
        doc = editor.document()
        assert doc is not None
        block = doc.findBlockByNumber(sourceline - 1)  # blockNumber() is zero based
        if not block.isValid():
            return found_tag
        editor.highlighter.join()
        c = editor.textCursor()
        ud = block.userData()
        all_tags = [] if not isinstance(ud, HTMLUserData) else [t for t in ud.tags if (t.is_start and not t.closing)]
        tag_names = [t.name for t in all_tags]
        if all_tags and tag_names[: len(tags)] == tags:
            c.setPosition(block.position() + all_tags[len(tags) - 1].offset)
            found_tag = True
        else:
            c.setPosition(block.position())
        if found_tag and attribute is not None:
            start_offset = c.position() - block.position()
            nblock, offset = find_attribute_in_tag(block, start_offset, attribute)
            if nblock is not None and offset is not None:
                c.setPosition(nblock.position() + offset)
        editor.setTextCursor(c)
        return found_tag

    def get_inner_HTML(self, editor: TextEdit) -> QTextCursor | None:
        """Select the inner HTML of the current tag. Return a cursor with the
        inner HTML selected or None."""
        editor.highlighter.join()
        c = editor.textCursor()
        block = c.block()
        offset = c.position() - block.position()
        nblock, boundary = next_tag_boundary(block, offset)
        assert nblock is not None and boundary is not None
        if boundary.is_start:
            # We are within the contents of a tag already
            tag = find_closest_containing_tag(block, offset)
        else:
            # We are inside a tag definition < | >
            if boundary.self_closing:
                return None  # self closing tags have no inner html
            tag = find_closest_containing_tag(nblock, boundary.offset + 1)
        if tag is None:
            return None
        ctag = find_closing_tag(tag)
        if ctag is None:
            return None
        c.setPosition(tag.end_block.position() + tag.end_offset + 1)
        c.setPosition(ctag.start_block.position() + ctag.start_offset, QTextCursor.MoveMode.KeepAnchor)
        return c

    def set_text_alignment(self, editor: TextEdit, value: str) -> int | None:
        """Set the text-align property on the current block tag(s)"""
        editor.highlighter.join()
        block_tag_names = BLOCK_TAG_NAMES - {'body'}  # ignore body since setting text-align globally on body is almost never what is wanted
        tags = []
        c = editor.textCursor()
        if c.hasSelection():
            start, end = min(c.anchor(), c.position()), max(c.anchor(), c.position())
            c.setPosition(start)
            block = c.block()
            while block.isValid() and block.position() < end:
                ud = block.userData()
                if isinstance(ud, HTMLUserData):
                    for tb in ud.tags:
                        if tb.is_start and not tb.closing and tb.name.lower() in block_tag_names:
                            nblock, boundary = next_tag_boundary(block, tb.offset)
                            if nblock is not None and boundary is not None and not boundary.is_start and not boundary.self_closing:
                                tags.append(Tag(block, tb, nblock, boundary))
                block = block.next()
        if not tags:
            c = editor.textCursor()
            block, offset = c.block(), c.positionInBlock()
            tag = find_closest_containing_block_tag(block, offset, block_tag_names)
            if tag is None:
                return error_dialog(
                    editor,
                    _('Not in a block tag'),
                    _('Cannot change text alignment as the cursor is not inside a block level tag, such as a &lt;p&gt; or &lt;div&gt; tag.'),
                    show=True,
                )
            tags = [tag]
        for tag in reversed(tags):
            set_style_property(tag, 'text-align', value, editor)

    def handle_key_press(self, ev: QKeyEvent, editor: TextEdit) -> bool:
        ev_text = ev.text()
        key = ev.key()
        is_xml = editor.syntax == 'xml'
        mods = ev.modifiers() & (
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier | Qt.KeyboardModifier.KeypadModifier
        )
        shifted_mods = ev.modifiers() & (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier
            | Qt.KeyboardModifier.KeypadModifier
            | Qt.KeyboardModifier.ShiftModifier
        )

        if tprefs['replace_entities_as_typed'] and (
            ';' in ev_text or (key == Qt.Key.Key_Semicolon and no_modifiers(ev, Qt.KeyboardModifier.ControlModifier, Qt.KeyboardModifier.AltModifier))
        ):
            self.replace_possible_entity(editor)
            return True

        if key in (Qt.Key.Key_Enter, Qt.Key.Key_Return) and no_modifiers(ev, Qt.KeyboardModifier.ControlModifier, Qt.KeyboardModifier.AltModifier):
            ls = get_leading_whitespace_on_block(editor)
            if ls == ' ':
                ls = ''  # Do not consider a single leading space as indentation
            if is_xml:
                count = 0
                for m in self.tag_pat.finditer(get_text_before_cursor(editor)[1]):
                    text = m.group()
                    if self.closing_pat.search(text) is not None:
                        count -= 1
                    elif self.self_closing_pat.search(text) is None:
                        count += 1
                if self.closing_tag_pat.match(get_text_after_cursor(editor)[1].lstrip()):
                    count -= 1
                if count > 0:
                    ls += editor.tw * ' '
            editor.textCursor().insertText('\n' + ls)
            return True

        if key == Qt.Key.Key_Slash:
            cursor, text = get_text_before_cursor(editor)
            if not text.rstrip().endswith('<'):
                return False
            text = expand_tabs(text.rstrip()[:-1], editor.tw)
            pls = get_leading_whitespace_on_block(editor, previous=True)
            if is_xml and not text.lstrip() and len(text) > 1 and len(text) >= len(pls):
                # Auto-dedent
                text = text[: -editor.tw] + '</'
                cursor.insertText(text)
                editor.setTextCursor(cursor)
                self.auto_close_tag(editor)
                return True
            if self.auto_close_tag(editor):
                return True

        if key == Qt.Key.Key_Home and smart_home(editor, ev):
            return True

        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            if not mods & Qt.KeyboardModifier.ControlModifier and smart_tab(editor, ev):
                return True

        if key == Qt.Key.Key_Backspace and smart_backspace(editor, ev):
            return True

        if key in (Qt.Key.Key_BraceLeft, Qt.Key.Key_BraceRight):
            if mods == Qt.KeyboardModifier.ControlModifier:
                if self.jump_to_enclosing_tag(editor, key == Qt.Key.Key_BraceLeft):
                    return True
        if key == Qt.Key.Key_T and shifted_mods in (
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        ):
            return self.select_tag_contents(editor)

        return False

    def replace_possible_entity(self, editor: TextEdit) -> None:
        c = editor.textCursor()
        c.insertText(';')
        c.setPosition(c.position() - min(c.positionInBlock(), MAX_ENTITY_NAME_LENGTH + 2), QTextCursor.MoveMode.KeepAnchor)
        text = editor.selected_text_from_cursor(c)
        m = entity_pat.search(text)
        if m is not None:
            ent = m.group()
            repl = xml_entity_to_unicode(m)
            if repl != ent:
                c.setPosition(c.position() + m.start(), QTextCursor.MoveMode.KeepAnchor)
                c.insertText(repl)
                editor.setTextCursor(c)

    def auto_close_tag(self, editor: TextEdit) -> bool:
        if not tprefs['auto_close_tags']:
            return False

        def check_if_in_tag(block: QTextBlock, offset: int = 0) -> bool:
            if block.isValid():
                text = block.text()
                close_pos = text.find('>', offset)
                open_pos = text.find('<', offset)
                if (close_pos > -1 and open_pos == -1) or (close_pos < open_pos):
                    return True
            return False

        editor.highlighter.join()
        c = editor.textCursor()
        block, offset = c.block(), c.positionInBlock()
        if check_if_in_tag(block, offset) or check_if_in_tag(block.next()):
            return False
        tag = find_closest_containing_tag(block, offset - 1, max_tags=4000)
        if tag is None:
            return False
        c.insertText(f'/{tag.name}>')
        editor.setTextCursor(c)
        return True

    def get_completion_data(self, editor: TextEdit, ev: QKeyEvent | None = None) -> CompletionData | None:
        c = editor.textCursor()
        block, offset = c.block(), c.positionInBlock()
        oblock, boundary = next_tag_boundary(block, offset, forward=False, max_lines=5)
        if oblock is None or boundary is None or not boundary.is_start or boundary.closing:
            # Not inside a opening tag definition
            return
        tagname = boundary.name.lower()
        startpos = oblock.position() + boundary.offset
        c.setPosition(c.position()), c.setPosition(startpos, QTextCursor.MoveMode.KeepAnchor)
        text = c.selectedText()
        m = self.complete_attr_pat.search(text)
        if m is None:
            return
        attr = m.group(1).lower().split(':')[-1]
        doc_name = editor.completion_doc_name
        if doc_name and attr in {'href', 'src'}:
            # A link
            query = m.group(2) or m.group(3) or ''
            c = current_container()
            names_type = {'a': 'text_link', 'img': 'image', 'image': 'image', 'link': 'stylesheet'}.get(tagname)
            idx = query.find('#')
            if idx > -1 and names_type in (None, 'text_link'):
                href, query = query[:idx], query[idx + 1 :]
                name = c.href_to_name(href) if href else doc_name
                if c.mime_map.get(name) in OEB_DOCS:
                    return 'complete_anchor', name, query

            return 'complete_names', (names_type, doc_name, c.root), query

    def find_text(self, pat: RegexPattern, cursor: QTextCursor, reverse: bool) -> tuple[bool, int, int]:
        from calibre.gui2.tweak_book.text_search import find_text_in_chunks

        chunks = []

        cstart = min(cursor.position(), cursor.anchor())
        cend = max(cursor.position(), cursor.anchor())
        if reverse:
            cend -= 1
        c = QTextCursor(cursor)
        c.setPosition(cstart)
        block = c.block()
        in_text = find_tag_definition(block, 0)[0] is None
        if in_text:
            # Check if we are in comment/PI/etc.
            pb = block.previous()
            while pb.isValid():
                pud = pb.userData()
                assert isinstance(pud, HTMLUserData)
                boundaries = pud.non_tag_structures
                if boundaries:
                    if boundaries[-1].is_start:
                        in_text = False
                    break
                pb = pb.previous()

        def append(text: str, start: int) -> None:
            text = text.replace(PARAGRAPH_SEPARATOR, '\n')
            after = start + len(text)
            if start <= cend and cstart < after:
                extra = after - (cend + 1)
                if extra > 0:
                    text = text[:-extra]
                extra = cstart - start
                if extra > 0:
                    text = text[extra:]
                chunks.append((text, start + max(extra, 0)))

        while block.isValid() and block.position() <= cend:
            ud = block.userData()
            assert isinstance(ud, HTMLUserData)
            boundaries = sorted(chain(ud.tags, ud.non_tag_structures), key=get_offset)
            if not boundaries:
                # Add the whole line
                if in_text:
                    text = block.text() + '\n'
                    append(text, block.position())
            else:
                start = block.position()
                c.setPosition(start)
                for b in boundaries:
                    if in_text:
                        c.setPosition(start + b.offset, QTextCursor.MoveMode.KeepAnchor)
                        if c.hasSelection():
                            append(c.selectedText(), c.anchor())
                    in_text = not b.is_start
                    c.setPosition(start + b.offset + 1)
                if in_text:
                    # Add remaining text in block
                    c.setPosition(block.position() + boundaries[-1].offset + 1)
                    c.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
                    if c.hasSelection():
                        append(c.selectedText() + '\n', c.anchor())
            block = block.next()
        s, e = find_text_in_chunks(pat, chunks)
        return s != -1 and e != -1, s, e


if __name__ == '__main__':  # {{{
    from calibre.gui2.tweak_book.editor.widget import launch_editor

    if sys.argv[-1].endswith('.html'):
        with open(sys.argv[-1], 'rb') as f:
            raw = f.read().decode('utf-8')
    else:
        raw = '''\
<!DOCTYPE html>
<html xml:lang="en" lang="en">
<!--
-->
    <head>
        <meta charset="utf-8" />
        <title>A title with a tag <span> in it, the tag is treated as normal text</title>
        <style type="text/css">
            body {
                  color: green;
                  font-size: 12pt;
            }
        </style>
        <style type="text/css">p.small { font-size: x-small; color:gray }</style>
    </head id="invalid attribute on closing tag">
    <body lang="en_IN"><p:
        <!-- The start of the actual body text -->
        <h1 lang="en_US">A heading that should appear in bold, with an <i>italic</i> word</h1>
        <p>Some text with inline formatting, that is syntax highlighted. A <b>bold</b> word, and an <em>italic</em> word. \
<i>Some italic text with a <b>bold-italic</b> word in </i>the middle.</p>
        <!-- Let's see what exotic constructs like namespace prefixes and empty attributes look like -->
        <svg:svg xmlns:svg="http://whatever" />
        <input disabled><input disabled /><span attr=<></span>
        <!-- Non-breaking spaces are rendered differently from normal spaces, so that they stand out -->
        <p>Some\xa0words\xa0separated\xa0by\xa0non\u2011breaking\xa0spaces and non\u2011breaking hyphens.</p>
        <p>Some non-BMP unicode text:\U0001f431\U0001f431\U0001f431</p>
    </body>
</html>
'''

    def callback(ed: TextEditor) -> None:
        import regex

        ed.find_text(regex.compile(r'A bold word'))

    launch_editor(raw, path_is_raw=True, syntax='html', callback=callback)
# }}}
