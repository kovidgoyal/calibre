#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import re
from collections import Counter
from itertools import pairwise
from typing import TYPE_CHECKING, cast

from lxml import etree

from calibre.ebooks.docx.writer.container import create_skeleton, page_effective_area, page_size
from calibre.ebooks.docx.writer.fonts import FontsManager
from calibre.ebooks.docx.writer.images import ImagesManager
from calibre.ebooks.docx.writer.links import LinksManager
from calibre.ebooks.docx.writer.lists import ListsManager
from calibre.ebooks.docx.writer.notes import NotesManager
from calibre.ebooks.docx.writer.styles import FloatSpec, StylesManager, border_edges
from calibre.ebooks.docx.writer.tables import Cell, Table
from calibre.ebooks.oeb.base import XPath, barename
from calibre.utils.localization import lang_as_iso639_1

if TYPE_CHECKING:
    from types import TracebackType

    from lxml.etree import _Element

    from calibre.ebooks.docx.names import DOCXNamespace
    from calibre.ebooks.docx.writer.container import DOCX
    from calibre.ebooks.docx.writer.images import Image
    from calibre.ebooks.docx.writer.links import Link
    from calibre.ebooks.docx.writer.notes import Note, NotesType
    from calibre.ebooks.docx.writer.styles import CombinedStyle, DescendantTextStyle, TextStyle
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.oeb.base import Manifest, OEBBook
    from calibre.ebooks.oeb.stylizer import Style as St
    from calibre.ebooks.oeb.stylizer import Stylizer as Sz

# The whitespace characters that are collapsible under the CSS/HTML whitespace
# processing rules. Deliberately ASCII only: NBSP and the other non-breaking
# spaces (U+00A0, U+2007, U+202F, ...) are content, not whitespace, and must
# reach Word verbatim. Note that unlike oeb.base.COLLAPSE_RE this includes the
# form feed, since lxml refuses to serialize control characters.
COLLAPSIBLE_WS = ' \t\r\n\f\v'
COLLAPSE_WS_PAT = re.compile(f'[{COLLAPSIBLE_WS}]+')


def lang_for_tag(tag: _Element) -> str | None:
    for attr in ('lang', '{http://www.w3.org/XML/1998/namespace}lang'):
        val = lang_as_iso639_1(tag.get(attr))
        if val:
            return val
    return None


class TextRun:
    soft_hyphen_pat: re.Pattern[str] | None = None

    def __init__(self, namespace: DOCXNamespace, style: TextStyle, first_html_parent: _Element, lang: str | None = None) -> None:
        self.first_html_parent = first_html_parent
        if self.soft_hyphen_pat is None:
            TextRun.soft_hyphen_pat = self.soft_hyphen_pat = re.compile(r'(\xad)')
        self.style = style
        # (text, preserve_whitespace, bookmark) or (None, clear, bookmark) for breaks or (drawing, drawing_link, bookmark) for images
        self.texts: list[tuple[str | _Element | None, bool | str | Link | None, str | None]] = []
        self.link: Link | None = None
        self.lang = lang
        self.parent_style: TextStyle | None = None
        self.makeelement = namespace.makeelement
        self.descendant_style: DescendantTextStyle | None = None

    # Whether text, breaks and images can be appended to this run
    accepts_content = True

    def add_text(self, text: str, preserve_whitespace: bool, bookmark: str | None = None, link: Link | None = None) -> None:
        if not preserve_whitespace:
            text = COLLAPSE_WS_PAT.sub(' ', text)
            if text.strip(COLLAPSIBLE_WS) != text:
                # If preserve_whitespace is False, Word ignores leading and
                # trailing whitespace
                preserve_whitespace = True
        self.texts.append((text, preserve_whitespace, bookmark))
        self.link = link

    def add_break(self, clear: str = 'none', bookmark: str | None = None) -> None:
        self.texts.append((None, clear, bookmark))

    def add_image(self, drawing: _Element, bookmark: str | None = None, drawing_link: Link | None = None) -> None:
        # As for breaks, the second slot is overloaded, for drawings it holds
        # the link to put on the drawing itself (used for floating images)
        self.texts.append((drawing, drawing_link, bookmark))

    def serialize(self, p: _Element, links_manager: LinksManager, parent: _Element | None = None) -> None:
        makeelement = self.makeelement
        if parent is None:
            parent = p if self.link is None else links_manager.serialize_hyperlink(p, self.link)
        r = makeelement(parent, 'w:r')
        rpr = makeelement(r, 'w:rPr', append=False)
        if getattr(self.descendant_style, 'id', None) is not None:
            ds = self.descendant_style
            assert ds is not None
            makeelement(rpr, 'w:rStyle', w_val=cast('str', ds.id))  # ids are assigned in StylesManager.finalize()
        if self.lang:
            makeelement(rpr, 'w:lang', w_bidi=self.lang, w_val=self.lang, w_eastAsia=self.lang)
        if len(rpr) > 0:
            r.append(rpr)

        def add_text(text: str, preserve_whitespace: object) -> None:
            t = makeelement(r, 'w:t')
            t.text = text
            if preserve_whitespace:
                t.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')

        for text, preserve_whitespace, bookmark in self.texts:
            if bookmark is not None:
                bid = links_manager.bookmark_id
                makeelement(r, 'w:bookmarkStart', w_id=str(bid), w_name=bookmark)
            if text is None:
                makeelement(r, 'w:br', w_clear=cast('str', preserve_whitespace))  # holds clear for breaks
            elif hasattr(text, 'xpath'):
                drawing_link = cast('Link | None', preserve_whitespace)  # holds the link for images
                if drawing_link is not None:
                    links_manager.serialize_drawing_link(cast('_Element', text), drawing_link)
                r.append(cast('_Element', text))
            elif text:
                soft_hyphen_pat = self.soft_hyphen_pat
                assert soft_hyphen_pat is not None
                for x in soft_hyphen_pat.split(text):
                    if x == '\u00ad':
                        # trailing spaces in <w:t> before a soft hyphen are
                        # ignored, so put them in a preserve whitespace
                        # element with a single space.
                        if not preserve_whitespace and len(r) and r[-1].text and r[-1].text.endswith(' '):
                            r[-1].text = r[-1].text.rstrip(COLLAPSIBLE_WS)
                            add_text(' ', True)
                        makeelement(r, 'w:softHyphen')
                    elif x:
                        if not preserve_whitespace and x.startswith(' ') and len(r) and r[-1].tag and 'softHyphen' in cast('str', r[-1].tag):
                            x = x.lstrip(COLLAPSIBLE_WS)
                            add_text(' ', True)
                        add_text(x, preserve_whitespace)
            else:
                add_text('', preserve_whitespace)
            if bookmark is not None:
                makeelement(r, 'w:bookmarkEnd', w_id=str(bid))

    def __repr__(self) -> str:
        return repr(self.texts)

    def is_empty(self) -> bool:
        if not self.texts:
            return True
        if len(self.texts) == 1 and self.texts[0][:2] == ('', False):
            return True
        return False

    def is_blank(self) -> bool:
        # Only collapsible whitespace and line breaks, which white-space: pre makes out of whitespace
        return all(text is None or (isinstance(text, str) and not text.strip(COLLAPSIBLE_WS)) for text, preserve_whitespace, bookmark in self.texts)

    @property
    def has_text(self) -> bool:
        return any(isinstance(text, str) for text, preserve_whitespace, bookmark in self.texts)

    @property
    def style_weight(self) -> int:
        ans = 0
        for text, preserve_whitespace, bookmark in self.texts:
            if isinstance(text, str):
                ans += len(text)
        return ans


class NoteReferenceRun(TextRun):
    """
    A reference to a footnote/endnote. The first reference to a note is a
    native note reference, subsequent references are NOTEREF fields that
    display the number of the note.
    """

    def __init__(
        self,
        namespace: DOCXNamespace,
        style: TextStyle,
        first_html_parent: _Element,
        note: Note,
        notes_type: NotesType,
        is_first_reference: bool,
        bookmark: str | None = None,
    ) -> None:
        super().__init__(namespace, style, first_html_parent)
        self.note, self.notes_type, self.is_first_reference, self.bookmark = note, notes_type, is_first_reference, bookmark

    accepts_content = False

    def serialize(self, p: _Element, links_manager: LinksManager, parent: _Element | None = None) -> None:
        makeelement = self.makeelement
        parent = p if parent is None else parent
        bookmarks = [b for b in (self.bookmark, self.note.ref_bookmark if self.is_first_reference else None) if b]
        bids = []
        for b in bookmarks:
            bids.append(str(links_manager.bookmark_id))
            makeelement(parent, 'w:bookmarkStart', w_id=bids[-1], w_name=b)
        if self.is_first_reference:
            r = makeelement(parent, 'w:r')
        else:
            fld = makeelement(parent, 'w:fldSimple', w_instr=f' NOTEREF {self.note.ref_bookmark} \\f \\h ')
            r = makeelement(fld, 'w:r')
        makeelement(makeelement(r, 'w:rPr'), 'w:rStyle', w_val=note_reference_style_id(self.notes_type))
        if self.is_first_reference:
            makeelement(r, 'w:footnoteReference' if self.notes_type == 'footnotes' else 'w:endnoteReference', w_id=str(self.note.number))
        else:
            makeelement(r, 'w:t').text = str(self.note.number)
        for bid in bids:
            makeelement(parent, 'w:bookmarkEnd', w_id=bid)

    def is_empty(self) -> bool:
        return False

    def is_blank(self) -> bool:
        return False


def note_reference_style_id(notes_type: NotesType) -> str:
    return 'FootnoteReference' if notes_type == 'footnotes' else 'EndnoteReference'


class Block:
    def __init__(
        self,
        namespace: DOCXNamespace,
        styles_manager: StylesManager,
        links_manager: LinksManager,
        html_block: _Element,
        style: St,
        is_table_cell: bool = False,
        float_spec: FloatSpec | None = None,
        is_list_item: bool = False,
        parent_bg: str | None = None,
    ) -> None:
        self.force_not_empty = False
        self.namespace = namespace
        self.bookmarks: set[str] = set()
        self.list_tag = (html_block, style) if is_list_item else None
        self.is_first_block = False
        self.numbering_id: tuple[int, int] | None = None
        self.parent_items: list[Block | Table] | None = None
        self.html_block = html_block
        html_block_tag = html_block.tag
        assert isinstance(html_block_tag, str)  # blocks are only created for elements with str tags
        self.html_tag = barename(html_block_tag)
        self.float_spec = float_spec
        if float_spec is not None:
            float_spec.blocks.append(self)
        self.html_style = style
        self.style = styles_manager.create_block_style(style, html_block, is_table_cell=is_table_cell, parent_bg=parent_bg)
        self.styles_manager, self.links_manager = styles_manager, links_manager
        self.keep_next = False
        self.runs: list[TextRun] = []
        self.skipped = False
        self.linked_style: CombinedStyle | None = None
        self.page_break_before = style['page-break-before'] == 'always'
        self.keep_lines = style['page-break-inside'] == 'avoid'
        self.page_break_after = False
        self.block_lang: str | None = None
        # The position of the break for the last newline in preformatted text
        self.final_newline: tuple[TextRun, int] | None = None

    def resolve_skipped(self, next_block: Block) -> None:
        if not self.is_empty():
            return
        if len(self.html_block) > 0 and self.html_block[0] is next_block.html_block:
            self.skipped = True
            if self.list_tag is not None:
                next_block.list_tag = self.list_tag

    def add_text(
        self,
        text: str,
        style: St,
        ignore_leading_whitespace: bool = False,
        html_parent: _Element | None = None,
        is_parent_style: bool = False,
        bookmark: str | None = None,
        link: Link | None = None,
        lang: str | None = None,
    ) -> None:
        ws = style['white-space']
        preserve_whitespace = ws in {'pre', 'pre-wrap', '-o-pre-wrap'}
        ts = self.styles_manager.create_text_style(style, is_parent_style=is_parent_style)
        if not preserve_whitespace and self.ends_with_break():
            # Like a browser, dont indent the new line with collapsible whitespace
            text = text.lstrip(' \t' if ws == 'pre-line' else COLLAPSIBLE_WS)
        # Each source anchor has its own link tuple, even when its destination and tooltip match another anchor.
        if self.runs and self.runs[-1].accepts_content and ts == self.runs[-1].style and link is self.runs[-1].link and lang == self.runs[-1].lang:
            run = self.runs[-1]
        else:
            run = TextRun(self.namespace, ts, self.html_block if html_parent is None else html_parent, lang=lang)
            self.runs.append(run)
        if ignore_leading_whitespace and not preserve_whitespace:
            text = text.lstrip(COLLAPSIBLE_WS)
        if preserve_whitespace or ws == 'pre-line':
            for line in text.splitlines(keepends=True):
                content = line.splitlines()[0]
                run.add_text(content, preserve_whitespace, bookmark=bookmark, link=link)
                bookmark = None
                if content != line:  # the line ends with a newline
                    run.add_break()
                    self.final_newline = run, len(run.texts) - 1
            if bookmark is not None:  # there was no text, as for an empty anchor
                run.add_text('', False, bookmark=bookmark, link=link)
        else:
            run.add_text(text, preserve_whitespace, bookmark=bookmark, link=link)

    def ends_with_break(self) -> bool:
        for run in reversed(self.runs):
            if not run.accepts_content:
                return False
            for content, _, _ in reversed(run.texts):
                if content != '':  # empty text is used to hold bookmarks
                    return content is None
        return False

    def remove_final_newline(self) -> None:
        "Like a browser, ignore a newline at the end of a block, in Word it would be an empty line"
        if self.final_newline is None:
            return
        newline_run, pos = self.final_newline
        for run in reversed(self.runs):
            if not run.accepts_content:
                return
            for i in range(len(run.texts) - 1, -1, -1):
                if run.texts[i][0] != '':  # empty text is used to hold bookmarks
                    if run is newline_run and i == pos:
                        del run.texts[i]
                    return

    def add_break(self, clear: str = 'none', bookmark: str | None = None) -> None:
        if self.runs and self.runs[-1].accepts_content:
            run = self.runs[-1]
        else:
            run = TextRun(self.namespace, self.styles_manager.create_text_style(self.html_style), self.html_block)
            self.runs.append(run)
        run.add_break(clear=clear, bookmark=bookmark)

    def add_note_reference(self, style: St, note: Note, notes_type: NotesType, is_first_reference: bool, bookmark: str | None = None) -> None:
        ts = self.styles_manager.create_text_style(style)
        self.runs.append(NoteReferenceRun(self.namespace, ts, self.html_block, note, notes_type, is_first_reference, bookmark=bookmark))

    def add_image(self, drawing: _Element, bookmark: str | None = None, link: Link | None = None, floating: bool = False) -> None:
        drawing_link = None
        if link is not None and floating:
            # Floating image, the link must go on the image itself, not on the
            # run. Insert it before any runs of the same link so as not to
            # split the <w:hyperlink> of the surrounding text into two. At
            # worst, this moves the floating image up to the line on which
            # the link starts.
            link, drawing_link = None, link
            pos = len(self.runs)
            while pos > 0 and self.runs[pos - 1].link is drawing_link:
                pos -= 1
        else:
            pos = len(self.runs)
        if pos > 0 and self.runs[pos - 1].accepts_content and link is self.runs[pos - 1].link:
            run = self.runs[pos - 1]
        else:
            run = TextRun(self.namespace, self.styles_manager.create_text_style(self.html_style), self.html_block)
            run.link = link
            self.runs.insert(pos, run)
        run.add_image(drawing, bookmark=bookmark, drawing_link=drawing_link)

    def serialize(self, body: _Element) -> None:
        makeelement = self.namespace.makeelement
        p = makeelement(body, 'w:p')
        end_bookmarks: list[str] = []
        for bmark in self.bookmarks:
            end_bookmarks.append(str(self.links_manager.bookmark_id))
            makeelement(p, 'w:bookmarkStart', w_id=end_bookmarks[-1], w_name=bmark)
        if self.block_lang:
            rpr = makeelement(p, 'w:rPr')
            makeelement(rpr, 'w:lang', w_val=self.block_lang, w_bidi=self.block_lang, w_eastAsia=self.block_lang)

        ppr = makeelement(p, 'w:pPr')
        if self.keep_next:
            makeelement(ppr, 'w:keepNext')
        if self.float_spec is not None:
            self.float_spec.serialize(self, ppr)
        if self.numbering_id is not None:
            numpr = makeelement(ppr, 'w:numPr')
            makeelement(numpr, 'w:ilvl', w_val=str(self.numbering_id[1]))
            makeelement(numpr, 'w:numId', w_val=str(self.numbering_id[0]))
        if self.linked_style is not None:
            makeelement(ppr, 'w:pStyle', w_val=cast('str', self.linked_style.id))  # ids are assigned in StylesManager.finalize()
        elif self.style.id:
            makeelement(ppr, 'w:pStyle', w_val=self.style.id)
        if self.is_first_block:
            makeelement(ppr, 'w:pageBreakBefore', w_val='off')
        elif self.page_break_before:
            makeelement(ppr, 'w:pageBreakBefore', w_val='on')
        if self.keep_lines:
            makeelement(ppr, 'w:keepLines', w_val='on')
        current_link, parent = None, p
        for run in self.runs:
            if run.link is not current_link:
                current_link = run.link
                parent = p if current_link is None else self.links_manager.serialize_hyperlink(p, current_link)
            run.serialize(p, self.links_manager, parent=parent)
        for bmark in end_bookmarks:
            makeelement(p, 'w:bookmarkEnd', w_id=bmark)

    def is_blank(self) -> bool:
        "True if there is nothing to see in this block, unlike is_empty() this ignores whitespace"
        if self.force_not_empty or self.list_tag is not None or self.html_tag == 'hr' or self.style.background_color:
            return False
        if any(getattr(self.style, f'border_{edge}_width') and getattr(self.style, f'border_{edge}_style') != 'none' for edge in border_edges):
            return False
        return all(run.is_blank() for run in self.runs)

    def __repr__(self) -> str:
        return f'Block({self.runs!r})'

    __str__ = __repr__

    def is_empty(self) -> bool:
        if self.force_not_empty:
            return False
        return all(run.is_empty() for run in self.runs)

    def is_invisible(self) -> bool:
        "True if a browser would show nothing at all for this block"
        return self.is_empty() and self.is_blank() and self.float_spec is None and self.html_style._get('height') == 'auto'

    @property
    def run_bookmarks(self) -> set[str]:
        return {bookmark for run in self.runs for _, _, bookmark in run.texts if bookmark is not None}


class Blocks:
    def __init__(self, namespace: DOCXNamespace, styles_manager: StylesManager, links_manager: LinksManager) -> None:
        self.top_bookmark: str | None = None
        self.namespace = namespace
        self.styles_manager = styles_manager
        self.links_manager = links_manager
        self.all_blocks: list[Block] = []
        self.pos = 0
        self.current_block: Block | None = None
        self.items: list[Block | Table] = []
        self.tables: list[Table] = []
        self.current_table: Table | None = None
        self.open_html_blocks: set[_Element] = set()
        self.html_tag_start_blocks: dict[_Element, Block] = {}

    def end_current_block(self) -> None:
        block, self.current_block = self.current_block, None
        if block is None:
            return
        # Text before the first row of a table, such as its caption, is placed before the table
        table = next((t for t in reversed(self.tables) if t.has_rows), None)
        if table is None:
            self.block_map[block] = len(self.items)
            self.items.append(block)
            block.parent_items = self.items
        elif table.needs_new_cell and block.is_blank():
            # For example, the whitespace after a comment between two cells
            self.discard_blank_block(block)
            return
        else:
            table.add_block(block)
        self.all_blocks.append(block)

    def discard_blank_block(self, block: Block) -> None:
        # Keep the targets of links, a table with rows always has a previous block
        previous = self.all_blocks[-1]
        previous.bookmarks.update(block.bookmarks)
        previous.bookmarks.update(block.run_bookmarks)
        if block.float_spec is not None:
            block.float_spec.blocks.remove(block)

    def start_new_block(
        self, html_block: _Element, style: St, is_table_cell: bool = False, float_spec: FloatSpec | None = None, is_list_item: bool = False
    ) -> Block:
        parent_bg = None
        if html_block is not None:
            p = html_block.getparent()
            b = self.html_tag_start_blocks.get(p)
            if b is not None:
                ps = self.styles_manager.styles_for_html_blocks.get(p)
                if ps is not None and ps.background_color is not None:
                    parent_bg = ps.background_color
        self.end_current_block()
        self.current_block = Block(
            self.namespace,
            self.styles_manager,
            self.links_manager,
            html_block,
            style,
            is_table_cell=is_table_cell,
            float_spec=float_spec,
            is_list_item=is_list_item,
            parent_bg=parent_bg,
        )
        self.html_tag_start_blocks[html_block] = self.current_block
        self.open_html_blocks.add(html_block)
        return self.current_block

    def start_new_table(self, html_tag: _Element, tag_style: St | None = None) -> None:
        self.current_table = Table(self.namespace, html_tag, tag_style)
        self.tables.append(self.current_table)

    def start_new_row(self, html_tag: _Element, tag_style: St) -> None:
        self.end_current_block()
        if self.current_table is None:
            self.start_new_table(html_tag)
        assert self.current_table is not None
        self.current_table.start_new_row(html_tag, tag_style)

    def start_new_cell(self, html_tag: _Element, tag_style: St) -> None:
        self.end_current_block()
        if self.current_table is None:
            self.start_new_table(html_tag)
        assert self.current_table is not None
        self.current_table.start_new_cell(html_tag, tag_style)

    def break_page_after(self, html_tag: _Element) -> None:
        "Start a new page after the last content of html_tag, which must be finished"
        if self.current_table is None:
            # A table without rows produces no output
            last = next((x for x in reversed(self.items) if first_block(x) is not None), None)
            if isinstance(last, Table) and html_tag in (last.html_tag, *last.html_tag.iterancestors()):
                last.page_break_after = True
                return
        if html_tag in self.html_tag_start_blocks:
            self.all_blocks[-1].page_break_after = True

    def finish_tag(self, html_tag: _Element) -> None:
        if html_tag in self.open_html_blocks:
            self.end_current_block()
            self.open_html_blocks.discard(html_tag)

        if self.current_table is not None:
            table_finished = self.current_table.finish_tag(html_tag)
            if table_finished:
                table = self.tables[-1]
                del self.tables[-1]
                if self.tables:
                    self.current_table = self.tables[-1]
                    self.current_table.add_table(table)
                else:
                    self.current_table = None
                    self.block_map[table] = len(self.items)
                    self.items.append(table)

    def serialize(self, body: _Element) -> None:
        for item in self.items:
            item.serialize(body)

    def delete_block_at(self, pos: int | None = None) -> None:
        pos = self.pos if pos is None else pos
        block = self.all_blocks[pos]
        del self.all_blocks[pos]
        bpos = self.block_map.pop(block, None)
        if bpos is not None:
            del self.items[bpos]
        else:
            items = self.items if block.parent_items is None else block.parent_items
            items.remove(block)
        block.parent_items = None
        if block.float_spec is not None:
            block.float_spec.blocks.remove(block)
        try:
            next_block = self.all_blocks[pos]
            next_block.bookmarks.update(block.bookmarks)
            next_block.page_break_before |= block.page_break_before
            next_block.page_break_after |= block.page_break_after
        except IndexError, KeyError:
            pass

    def __enter__(self) -> None:
        self.pos = len(self.all_blocks)
        self.block_map: dict[Block | Table, int] = {}

    def __exit__(self, etype: type[BaseException] | None, value: BaseException | None, traceback: TracebackType | None) -> None:
        if value is not None:
            return  # Since there was an exception, the data structures are not in a consistent state
        if self.current_block is not None:
            self.all_blocks.append(self.current_block)
        self.current_block = None
        if len(self.all_blocks) > self.pos and self.all_blocks[self.pos].is_empty():
            # Delete the empty block corresponding to the <body> tag when the
            # body tag has no inline content before its first sub-block
            self.delete_block_at(self.pos)
        if self.pos > 0 and self.pos < len(self.all_blocks):
            # Insert a page break corresponding to the start of the html file
            self.all_blocks[self.pos].page_break_before = True
            if self.top_bookmark is not None:
                self.all_blocks[self.pos].bookmarks.add(self.top_bookmark)
        self.top_bookmark = None
        self.block_map = {}

    def apply_page_break_after(self) -> None:
        # Only breaks between the top level paragraphs and tables are possible
        content = [(item, block) for item in self.items if (block := first_block(item)) is not None]
        for (item, _), (_, next_block) in pairwise(content):
            if item.page_break_after:
                next_block.page_break_before = True

    def collapse_page_breaks(self) -> None:
        "Like a browser, treat page breaks with nothing visible between them as a single break"
        redundant: set[Block] = set()
        invisible: list[Block] = []  # the consecutive invisible blocks before the current item
        for item in self.items:
            block = first_block(item)
            if block is None:
                continue
            if block.page_break_before:
                first = next((i for i, b in enumerate(invisible) if b.page_break_before), len(invisible))
                redundant.update(invisible[first:])
            if block is item and block.is_invisible():
                invisible.append(block)
            else:
                invisible = []
        for pos in range(len(self.all_blocks) - 1, -1, -1):
            block = self.all_blocks[pos]
            if block in redundant:
                block.bookmarks.update(block.run_bookmarks)
                self.delete_block_at(pos)

    def resolve_language(self) -> None:
        default_lang = self.styles_manager.document_lang
        for block in self.all_blocks:
            count: Counter[str | None] = Counter()
            for run in block.runs:
                # Runs containing only images have no language and must not
                # influence the language of the block
                if run.has_text:
                    count[run.lang] += 1
            if count:
                block.block_lang = bl = count.most_common(1)[0][0]
                for run in block.runs:
                    if run.lang == bl:
                        run.lang = None
                if bl == default_lang:
                    block.block_lang = None


def first_block(item: Block | Table) -> Block | None:
    "The first paragraph of a top level item, None if the item produces no output"
    if isinstance(item, Block):
        return item
    for row in item.rows:
        for cell in row.cells:
            if isinstance(cell, Cell):
                for child in cell.items:
                    if (ans := first_block(child)) is not None:
                        return ans
    return None


def is_table_structure(html_tag: _Element, stylizer: Sz) -> bool:
    """
    True if the borders, margins, etc. of this element belong to a table or row
    in Word. An element with display: table but no rows or cells, as used for
    centering, is just a normal block.
    """
    display = stylizer.style(html_tag)._get('display')
    if display in {'table-row', 'table-row-group', 'table-header-group', 'table-footer-group'}:
        return True
    return display in {'table', 'inline-table'} and any(
        stylizer.style(child)._get('display') in {'table-row', 'table-cell', 'table-row-group', 'table-header-group', 'table-footer-group'}
        for child in html_tag.iterchildren('*')
    )


class Convert:
    # Word does not apply default styling to hyperlinks, so we ensure they get
    # default styling (the conversion pipeline does not apply any styling to
    # them).
    base_css = '''
    a[href] { text-decoration: underline; color: blue }
    '''

    def __init__(self, oeb: OEBBook, docx: DOCX, mi: Metadata, add_cover: bool, add_toc: bool) -> None:
        self.oeb, self.docx, self.add_cover, self.add_toc = oeb, docx, add_cover, add_toc
        self.log, self.opts = docx.log, docx.opts
        self.mi = mi
        self.cover_img: Image | _Element | None = None
        p = self.opts.output_profile
        p.width_pts, p.height_pts = page_effective_area(self.opts)

    def __call__(self) -> None:
        from calibre.ebooks.oeb.transforms.rasterize import SVGRasterizer

        self.svg_rasterizer = SVGRasterizer(base_css=self.base_css)
        self.svg_rasterizer(self.oeb, self.opts)

        self.styles_manager = StylesManager(self.docx.namespace, self.log, self.mi.language)
        self.links_manager = LinksManager(self.docx.namespace, self.docx.document_relationships, self.log)
        self.images_manager = ImagesManager(self.oeb, self.docx.document_relationships, self.opts, self.svg_rasterizer)
        self.lists_manager = ListsManager(self.docx)
        self.fonts_manager = FontsManager(self.docx.namespace, self.oeb, self.opts)
        self.blocks = Blocks(self.docx.namespace, self.styles_manager, self.links_manager)
        self.current_link: Link | None = None
        self.current_lang: str | None = None
        self.notes_manager: NotesManager | None = None
        self.note_blocks: dict[Note, Blocks] = {}
        self.referenced_notes: set[Note] = set()
        self.rendering_note: _Element | None = None
        notes_type = self.opts.docx_notes
        if notes_type in ('footnotes', 'endnotes'):
            nm = NotesManager(self.oeb, notes_type, self.svg_rasterizer.stylizer, self.log)
            if nm():
                self.notes_manager = nm
                self.links_manager.skipped_anchors = nm.skipped_anchors()

        for item in self.oeb.spine:
            self.log.debug('Processing', item.href)
            self.process_item(item)
        if self.notes_manager is not None:
            self.render_notes(self.notes_manager)
        if self.add_toc:
            self.links_manager.process_toc_links(self.oeb)

        if self.add_cover and self.oeb.metadata.cover and str(self.oeb.metadata.cover[0]) in self.oeb.manifest.ids:
            cover_id = str(self.oeb.metadata.cover[0])
            item = self.oeb.manifest.ids[cover_id]
            self.cover_img = self.images_manager.read_image(item.href)

        all_blocks = self.blocks.all_blocks
        remove_blocks = []
        for i, block in enumerate(all_blocks):
            try:
                nb = all_blocks[i + 1]
            except IndexError:
                break
            block.resolve_skipped(nb)
            if block.skipped:
                remove_blocks.append((i, block))
        for pos, block in reversed(remove_blocks):
            self.blocks.delete_block_at(pos)
        self.blocks.apply_page_break_after()
        self.blocks.collapse_page_breaks()
        if self.blocks.all_blocks:
            self.blocks.all_blocks[0].is_first_block = True
        self.blocks.resolve_language()
        all_blocks = list(all_blocks)
        for blocks in self.note_blocks.values():
            blocks.resolve_language()
            all_blocks.extend(blocks.all_blocks)
        for block in all_blocks:
            block.remove_final_newline()

        if self.cover_img is not None:
            # cover_img is the Image from read_image() at this point
            self.cover_img = self.images_manager.create_cover_markup(
                cast('Image', self.cover_img), self.opts.preserve_cover_aspect_ratio, *page_size(self.opts)
            )
        self.lists_manager.finalize(all_blocks)
        self.styles_manager.finalize(all_blocks)
        self.write()

    def abshref(self, x: str) -> str:
        return x

    def process_item(self, item: Manifest.Item) -> None:
        self.current_item = item
        stylizer = self.svg_rasterizer.stylizer(item)
        self.abshref = self.images_manager.abshref = item.abshref  # ty: ignore[invalid-assignment]  # instance attribute shadows the default method

        root = item.data
        assert isinstance(root, etree._Element)  # spine items are parsed HTML
        self.current_lang = lang_for_tag(root) or self.styles_manager.document_lang
        num_blocks = len(self.blocks.all_blocks)
        for i, body in enumerate(XPath('//h:body')(root)):
            with self.blocks:
                self.blocks.top_bookmark = self.links_manager.bookmark_for_anchor(self.links_manager.top_anchor, self.current_item, body)
                self.process_tag(body, stylizer, is_first_tag=i == 0)
        if len(self.blocks.all_blocks) == num_blocks:
            self.links_manager.empty_hrefs.add(item.href)

    def process_tag(self, html_tag: _Element, stylizer: Sz, is_first_tag: bool = False, float_spec: FloatSpec | None = None) -> None:
        html_tag_name = html_tag.tag
        assert isinstance(html_tag_name, str)  # only called for elements with str tags
        tagname = barename(html_tag_name)
        tag_style = stylizer.style(html_tag)
        ignore_tag_contents = tagname in {'script', 'style', 'title', 'meta'} or tag_style.is_hidden
        display = cast('str', tag_style._get('display'))  # the display default is a str
        is_block = False
        if (nm := self.notes_manager) is not None:
            if html_tag is self.rendering_note:
                if display == 'list-item':
                    display = 'block'  # Word numbers the notes, so dont output the list number
            elif html_tag in nm.skipped_elements:
                ignore_tag_contents = True
                is_block = display not in ('inline', 'inline-block')
            elif self.rendering_note is None and (note := nm.note_for_ref.get(html_tag)) is not None:
                ignore_tag_contents = True
                self.add_note_reference(html_tag, note, nm.notes_type, stylizer)

        if not ignore_tag_contents:
            previous_link = self.current_link
            if tagname == 'a' and html_tag.get('href'):
                # href is not empty, checked above
                self.current_link = (self.current_item, cast('str', html_tag.get('href')), html_tag.get('title'))
            previous_lang = self.current_lang
            tag_lang = lang_for_tag(html_tag)
            if tag_lang:
                self.current_lang = tag_lang

            is_float = tag_style['float'] in {'left', 'right'} and not is_first_tag
            if float_spec is None and is_float:
                float_spec = FloatSpec(self.docx.namespace, html_tag, tag_style)

            if display in {'inline', 'inline-block'} or tagname == 'br':  # <br> has display:block but we don't want to start a new paragraph
                if is_float and float_spec is not None and float_spec.is_dropcaps:
                    self.add_block_tag(tagname, html_tag, tag_style, stylizer, float_spec=float_spec)
                    float_spec = None
                else:
                    self.add_inline_tag(tagname, html_tag, tag_style, stylizer)
            elif display == 'list-item':
                self.add_block_tag(tagname, html_tag, tag_style, stylizer, is_list_item=True)
            elif (display.startswith('table') or display == 'inline-table') and (tagname != 'img' or display == 'table-cell'):
                if display == 'table-cell':
                    self.blocks.start_new_cell(html_tag, tag_style)
                    self.add_block_tag(tagname, html_tag, tag_style, stylizer, is_table_cell=True)
                else:
                    if display == 'table-row':
                        self.blocks.start_new_row(html_tag, tag_style)
                    elif display in {'table', 'inline-table'}:
                        self.blocks.end_current_block()
                        self.blocks.start_new_table(html_tag, tag_style)
                    if html_tag.text and html_tag.text.strip(COLLAPSIBLE_WS):
                        # Captions and other text that is not in a cell
                        self.add_block_tag(tagname, html_tag, tag_style, stylizer, float_spec=float_spec, is_table_cell=is_table_structure(html_tag, stylizer))
            elif tagname == 'img' and is_float:
                # Image is floating so don't start a new paragraph for it
                self.add_inline_tag(tagname, html_tag, tag_style, stylizer)
            else:
                if tagname == 'hr':
                    for edge in 'right bottom left'.split():
                        tag_style.set(f'border-{edge}-style', 'none')
                self.add_block_tag(tagname, html_tag, tag_style, stylizer, float_spec=float_spec)

            for child in html_tag.iterchildren():
                if isinstance(getattr(child, 'tag', None), (str, bytes)):
                    self.process_tag(child, stylizer, float_spec=float_spec)
                else:  # Comment/PI/etc.
                    tail = getattr(child, 'tail', None)
                    if tail:
                        block = self.create_block_from_parent(html_tag, stylizer)
                        block.add_text(tail, tag_style, is_parent_style=False, link=self.current_link, lang=self.current_lang)

            is_block = html_tag in self.blocks.open_html_blocks
            self.blocks.finish_tag(html_tag)
            after = tag_style['page-break-after']
            if after == 'always' and (is_block or display in {'table', 'inline-table'}):
                self.blocks.break_page_after(html_tag)
            elif after == 'avoid' and is_block:
                # A wrapper ending in a block has already closed its last paragraph.
                self.blocks.all_blocks[-1].keep_next = True

            self.current_link = previous_link
            self.current_lang = previous_lang

        # Now, process the tail if any

        ignore_whitespace_tail = is_block or display.startswith('table')
        if not is_first_tag and html_tag.tail and (not ignore_whitespace_tail or html_tag.tail.strip(COLLAPSIBLE_WS)):
            # Ignore trailing space after a block tag, as otherwise it will
            # become a new empty paragraph
            block = self.create_block_from_parent(html_tag, stylizer)
            block.add_text(
                html_tag.tail,
                stylizer.style(cast('_Element', html_tag.getparent())),  # all processed tags are inside <body>
                is_parent_style=True,
                link=self.current_link,
                lang=self.current_lang,
            )

    def create_block_from_parent(self, html_tag: _Element, stylizer: Sz) -> Block:
        if self.blocks.current_block is not None:
            return self.blocks.current_block
        parent = html_tag.getparent()
        assert parent is not None  # all processed tags are inside <body>
        block = self.blocks.start_new_block(parent, stylizer.style(parent), is_table_cell=is_table_structure(parent, stylizer))
        # A continuation must not repeat the parent's page break.
        block.page_break_before = False
        return block

    def add_block_tag(
        self,
        tagname: str,
        html_tag: _Element,
        tag_style: St,
        stylizer: Sz,
        is_table_cell: bool = False,
        float_spec: FloatSpec | None = None,
        is_list_item: bool = False,
    ) -> None:
        block = self.blocks.start_new_block(html_tag, tag_style, is_table_cell=is_table_cell, float_spec=float_spec, is_list_item=is_list_item)
        anchor = html_tag.get('id') or html_tag.get('name')
        if anchor:
            block.bookmarks.add(self.bookmark_for_anchor(anchor, html_tag))
        if tagname == 'img':
            self.images_manager.add_image(html_tag, block, stylizer, as_block=True, link=self.current_link)
        else:
            text = html_tag.text
            is_list_item = tagname == 'li'
            has_sublist = is_list_item and len(html_tag) and isinstance(html_tag[0].tag, str) and barename(html_tag[0].tag) in ('ul', 'ol') and len(html_tag[0])
            if text and has_sublist and not text.strip(COLLAPSIBLE_WS):
                text = ''  # whitespace only, ignore
            if text:
                block.add_text(
                    text,
                    tag_style,
                    ignore_leading_whitespace=True,
                    is_parent_style=True,
                    link=self.current_link,
                    lang=self.current_lang,
                )
            elif has_sublist:
                block.force_not_empty = True

    def add_inline_tag(self, tagname: str, html_tag: _Element, tag_style: St, stylizer: Sz) -> None:
        anchor = html_tag.get('id') or html_tag.get('name') or None
        bmark = None
        if anchor:
            bmark = self.bookmark_for_anchor(anchor, html_tag)
        if tagname == 'br':
            if not self.is_trailing_break(html_tag, stylizer):
                block = self.create_block_from_parent(html_tag, stylizer)
                block.add_break(
                    clear={'both': 'all', 'left': 'left', 'right': 'right'}.get(tag_style['clear'], 'none'),
                    bookmark=bmark,
                )
            elif self.blocks.current_block is not None:
                # The newline before this ignored break is not at the end of the block
                self.blocks.current_block.final_newline = None
        elif tagname == 'img':
            block = self.create_block_from_parent(html_tag, stylizer)
            self.images_manager.add_image(html_tag, block, stylizer, bookmark=bmark, link=self.current_link)
        elif html_tag.text:
            block = self.create_block_from_parent(html_tag, stylizer)
            block.add_text(
                html_tag.text,
                tag_style,
                is_parent_style=False,
                bookmark=bmark,
                link=self.current_link,
                lang=self.current_lang,
            )
        elif bmark:
            block = self.create_block_from_parent(html_tag, stylizer)
            block.add_text('', tag_style, is_parent_style=False, bookmark=bmark, link=self.current_link, lang=self.current_lang)

    def is_trailing_break(self, br: _Element, stylizer: Sz) -> bool:
        """
        Whether br is at the end of its line, where it has no effect in HTML
        but would add an empty line in Word
        """
        parent = br.getparent()
        assert parent is not None  # all processed tags are inside <body>
        if br.tail and stylizer.style(parent)['white-space'] in {'pre', 'pre-wrap', '-o-pre-wrap', 'pre-line'}:
            return False
        # Look at what follows br and then what follows the inline elements containing it
        elem = br
        while True:
            if elem.tail and elem.tail.strip(COLLAPSIBLE_WS):
                return False
            for sibling in elem.itersiblings():
                if isinstance(sibling.tag, str) and not (style := stylizer.style(sibling)).is_hidden:
                    tag = barename(sibling.tag)
                    # Floated images do not start a new paragraph
                    if tag == 'br' or (tag == 'img' and style['float'] in ('left', 'right')):
                        return False
                    if style['display'] not in ('inline', 'inline-block'):
                        return True
                    if tag == 'img' or self.has_inline_content(sibling, stylizer):
                        return False
                if sibling.tail and sibling.tail.strip(COLLAPSIBLE_WS):
                    return False
            elem = elem.getparent()
            if elem is None or stylizer.style(elem)['display'] != 'inline':
                return True

    def has_inline_content(self, elem: _Element, stylizer: Sz) -> bool:
        """
        Whether there is any visible text, image or line break inside elem
        """
        if elem.text and elem.text.strip(COLLAPSIBLE_WS):
            return True
        for child in elem.iterchildren():
            # Comments and processing instructions have no visible contents
            if isinstance(child.tag, str) and not stylizer.style(child).is_hidden:
                if barename(child.tag) in ('br', 'img') or self.has_inline_content(child, stylizer):
                    return True
            if child.tail and child.tail.strip(COLLAPSIBLE_WS):
                return True
        return False

    def bookmark_for_anchor(self, anchor: str, html_tag: _Element) -> str:
        return self.links_manager.bookmark_for_anchor(anchor, self.current_item, html_tag)

    def add_note_reference(self, html_tag: _Element, note: Note, notes_type: NotesType, stylizer: Sz) -> None:
        is_first_reference = note not in self.referenced_notes
        if is_first_reference:
            self.referenced_notes.add(note)
            note.ref_bookmark = self.links_manager.unique_bookmark_name(f'_RefNote{note.number}')
        anchor = html_tag.get('id') or html_tag.get('name')
        bmark = self.bookmark_for_anchor(anchor, html_tag) if anchor else None
        parent = html_tag.getparent()
        assert parent is not None  # all processed tags are inside <body>
        block = self.create_block_from_parent(html_tag, stylizer)
        block.add_note_reference(stylizer.style(parent), note, notes_type, is_first_reference, bookmark=bmark)

    def render_notes(self, nm: NotesManager) -> None:
        body_blocks = self.blocks
        for note in nm.notes:
            item = note.item
            self.current_item = item
            stylizer = self.svg_rasterizer.stylizer(item)
            self.abshref = self.images_manager.abshref = item.abshref  # ty: ignore[invalid-assignment]  # instance attribute shadows the default method
            self.current_lang = None
            for x in note.container.iterancestors():
                if lang := lang_for_tag(x):
                    self.current_lang = lang
                    break
            self.current_lang = self.current_lang or self.styles_manager.document_lang
            self.current_link = None
            if note not in self.referenced_notes:
                # Should never happen as references are only converted if
                # they are output, but make sure no text is lost if it does.
                self.log.warn(f'The note at {item.href} was never referenced, adding it to the end of the document')
                self.rendering_note = note.container
                with body_blocks:
                    self.process_tag(note.container, stylizer, is_first_tag=True)
                self.rendering_note = None
                continue
            self.blocks = blocks = Blocks(self.docx.namespace, self.styles_manager, self.links_manager)
            self.rendering_note = note.container
            try:
                with blocks:
                    self.process_tag(note.container, stylizer, is_first_tag=True)
            finally:
                self.rendering_note = None
                self.blocks = body_blocks
            # Remove the empty blocks left behind by removing the links back
            # to the note reference and by wrapper tags.
            for i in range(len(blocks.all_blocks) - 1, -1, -1):
                if len(blocks.all_blocks) > 1 and blocks.all_blocks[i].is_empty():
                    blocks.delete_block_at(i)
            for b in blocks.all_blocks:
                b.page_break_before = b.page_break_after = False
            self.note_blocks[note] = blocks

    def serialize_notes(self, nm: NotesManager) -> None:
        namespace = self.docx.namespace
        makeelement = namespace.makeelement
        tag = 'w:footnote' if nm.notes_type == 'footnotes' else 'w:endnote'
        root = etree.Element(namespace.expand(f'w:{nm.notes_type}'), nsmap=self.docx.document.nsmap)
        for nid, sep in (('-1', 'separator'), ('0', 'continuationSeparator')):
            p = makeelement(makeelement(root, tag, w_type=sep, w_id=nid), 'w:p')
            makeelement(makeelement(p, 'w:pPr'), 'w:spacing', w_after='0', w_line='240', w_lineRule='auto')
            makeelement(makeelement(p, 'w:r'), f'w:{sep}')
        style_id = note_reference_style_id(nm.notes_type)
        for note in nm.notes:
            blocks = self.note_blocks.get(note)
            if blocks is None:
                continue
            ne = makeelement(root, tag, w_id=str(note.number))
            blocks.serialize(ne)
            if len(ne) and ne[0].tag == namespace.expand('w:p'):
                p = ne[0]
            else:
                p = makeelement(ne, 'w:p', append=False)
                ne.insert(0, p)
            ppr = p.find(namespace.expand('w:pPr'))
            pos = 0 if ppr is None else p.index(ppr) + 1
            r = makeelement(p, 'w:r', append=False)
            makeelement(makeelement(r, 'w:rPr'), 'w:rStyle', w_val=style_id)
            makeelement(r, 'w:footnoteRef' if nm.notes_type == 'footnotes' else 'w:endnoteRef')
            space = makeelement(p, 'w:r', append=False)
            t = makeelement(space, 'w:t')
            t.text = ' '
            t.set('{http://www.w3.org/XML/1998/namespace}space', 'preserve')
            p.insert(pos, r)
            p.insert(pos + 1, space)
        self.docx.notes = nm.notes_type, root
        rtype = namespace.names['FOOTNOTES' if nm.notes_type == 'footnotes' else 'ENDNOTES']
        self.docx.document_relationships.add_relationship(f'{nm.notes_type}.xml', rtype)

        # The note reference character style
        styles = self.docx.styles
        s = makeelement(styles, 'w:style', w_type='character', w_styleId=style_id)
        makeelement(s, 'w:name', w_val='footnote reference' if nm.notes_type == 'footnotes' else 'endnote reference')
        makeelement(s, 'w:uiPriority', w_val='99')
        makeelement(s, 'w:unhideWhenUsed')
        makeelement(makeelement(s, 'w:rPr'), 'w:vertAlign', w_val='superscript')

        if nm.notes_type == 'endnotes':
            # Word defaults to lower case roman numerals for endnotes
            sect_pr = self.docx.document.find(f'.//{namespace.expand("w:sectPr")}')
            if sect_pr is not None:
                endnote_pr = makeelement(sect_pr, 'w:endnotePr', append=False)
                makeelement(endnote_pr, 'w:numFmt', w_val='decimal')
                sect_pr.insert(0, endnote_pr)

    def write(self) -> None:
        self.docx.document, self.docx.styles, body = create_skeleton(self.opts)
        self.blocks.serialize(body)
        body.append(body[0])  # Move <sectPr> to the end
        if self.links_manager.toc:
            self.links_manager.serialize_toc(body, self.styles_manager.primary_heading_style)
        if self.cover_img is not None:
            self.images_manager.write_cover_block(body, cast('_Element', self.cover_img))  # replaced by the markup in __call__()
        self.styles_manager.serialize(self.docx.styles)
        self.images_manager.serialize(self.docx.images)
        self.fonts_manager.serialize(self.styles_manager.text_styles, self.docx.font_table, self.docx.embedded_fonts, self.docx.fonts)
        self.lists_manager.serialize(self.docx.numbering)
        if self.notes_manager is not None:
            self.serialize_notes(self.notes_manager)
