#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import string
from collections import OrderedDict
from typing import TYPE_CHECKING, Literal

from calibre.ebooks.metadata import roman

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from lxml.etree import _Element

    from calibre.ebooks.docx.container import Relationships
    from calibre.ebooks.docx.names import DOCXNamespace


NoteType = Literal['footnote', 'endnote']
# The default number formats used by Word when none is specified
DEFAULT_NUMBER_FORMATS: dict[NoteType, str] = {'footnote': 'decimal', 'endnote': 'lowerRoman'}
CHICAGO_SYMBOLS = '*\u2020\u2021\u00a7'
FULL_WIDTH_DIGITS = str.maketrans('0123456789', '\uff10\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19')


def format_note_number(num: int, fmt: str) -> str:
    """Format a note or list number the way Word does for the specified number
    format. Unsupported formats fall back to decimal."""
    if num > 0:
        if fmt == 'lowerRoman':
            return roman(num).lower()
        if fmt == 'upperRoman':
            return roman(num)
        if fmt in ('lowerLetter', 'upperLetter'):
            # Word goes a, b, ... z, aa, bb, ... zz, aaa, ...
            q, r = divmod(num - 1, 26)
            letters = string.ascii_lowercase if fmt == 'lowerLetter' else string.ascii_uppercase
            return letters[r] * (q + 1)
        if fmt == 'chicago':
            q, r = divmod(num - 1, len(CHICAGO_SYMBOLS))
            return CHICAGO_SYMBOLS[r] * (q + 1)
        if fmt == 'decimalEnclosedCircle' and num <= 20:
            return chr(0x245F + num)  # ① to ⑳
    if fmt == 'decimalZero' and 0 <= num < 10:
        return f'0{num}'
    if fmt == 'decimalFullWidth':
        return str(num).translate(FULL_WIDTH_DIGITS)
    return str(num)


class NoteNumbering:
    """
    The numbering properties for footnotes or endnotes, read from a
    w:footnotePr or w:endnotePr element. Properties that are not specified
    are None, so that section level properties can be layered over the
    document wide ones.
    """

    def __init__(self, restart: str | None = None, start: int | None = None, fmt: str | None = None) -> None:
        self.restart = restart
        self.start = start
        self.fmt = fmt

    @classmethod
    def from_elements(cls, namespace: DOCXNamespace, parents: Iterable[_Element], note_type: NoteType = 'footnote') -> NoteNumbering:
        ans = cls()
        for parent in parents:
            for props in namespace.XPath(f'./w:{note_type}Pr')(parent):
                for x in namespace.XPath('./w:numRestart[@w:val]')(props):
                    ans.restart = namespace.get(x, 'w:val')
                for x in namespace.XPath('./w:numStart[@w:val]')(props):
                    try:
                        ans.start = max(0, int(namespace.get(x, 'w:val', '')))
                    except ValueError:
                        pass
                for x in namespace.XPath('./w:numFmt[@w:val]')(props):
                    ans.fmt = namespace.get(x, 'w:val')
        return ans

    def layered_over(self, base: NoteNumbering) -> NoteNumbering:
        return NoteNumbering(
            base.restart if self.restart is None else self.restart,
            base.start if self.start is None else self.start,
            base.fmt if self.fmt is None else self.fmt,
        )


class Note:
    def __init__(self, namespace: DOCXNamespace, parent: _Element, rels: Relationships) -> None:
        self.type = namespace.get(parent, 'w:type', 'normal')
        self.parent = parent
        self.rels = rels
        self.namespace = namespace

    def __iter__(self) -> Iterator[_Element]:
        yield from self.namespace.descendants(self.parent, 'w:p', 'w:tbl')


class Footnotes:
    def __init__(self, namespace: DOCXNamespace) -> None:
        self.namespace = namespace
        self.footnotes: dict[str, Note] = {}
        self.endnotes: dict[str, Note] = {}
        # counter is used to create unique anchors. Footnotes and endnotes are
        # numbered independently, as in Word, and their numbering can restart
        # in every section.
        self.counter = 0
        self.numbers: dict[NoteType, int] = {'footnote': 0, 'endnote': 0}
        self.formats: dict[NoteType, str] = DEFAULT_NUMBER_FORMATS.copy()
        self.notes: dict[NoteType, OrderedDict[str, tuple[str, Note]]] = {'footnote': OrderedDict(), 'endnote': OrderedDict()}

    def __call__(self, footnotes: _Element | None, footnotes_rels: Relationships, endnotes: _Element | None, endnotes_rels: Relationships) -> None:
        XPath, get = self.namespace.XPath, self.namespace.get
        if footnotes is not None:
            for footnote in XPath('./w:footnote[@w:id]')(footnotes):
                fid = get(footnote, 'w:id')
                if fid:
                    self.footnotes[fid] = Note(self.namespace, footnote, footnotes_rels)

        if endnotes is not None:
            for endnote in XPath('./w:endnote[@w:id]')(endnotes):
                fid = get(endnote, 'w:id')
                if fid:
                    self.endnotes[fid] = Note(self.namespace, endnote, endnotes_rels)

    def start_section(self, footnote_numbering: NoteNumbering, endnote_numbering: NoteNumbering, is_first: bool) -> None:
        for note_type, numbering in (('footnote', footnote_numbering), ('endnote', endnote_numbering)):
            # Restarting on every page is not possible in a reflowable
            # document, so eachPage restarts in every section, since in Word
            # every section starts on a new page.
            if is_first or numbering.restart in ('eachSect', 'eachPage'):
                self.numbers[note_type] = (1 if numbering.start is None else numbering.start) - 1
            self.formats[note_type] = numbering.fmt or DEFAULT_NUMBER_FORMATS[note_type]

    def get_ref(self, ref: _Element, custom_mark: str | None = None) -> tuple[str, str] | tuple[None, None]:
        fid = self.namespace.get(ref, 'w:id')
        tag = ref.tag
        assert isinstance(tag, str)  # ref is a w:footnoteReference or w:endnoteReference element
        note_type: NoteType = 'footnote' if tag.endswith('}footnoteReference') else 'endnote'
        note = (self.footnotes if note_type == 'footnote' else self.endnotes).get(fid, None)
        if note is not None and note.type == 'normal':
            self.counter += 1
            anchor = f'note_{self.counter}'
            if custom_mark:
                # As in Word, notes with custom marks do not use up a number
                text = custom_mark
            else:
                self.numbers[note_type] += 1
                text = format_note_number(self.numbers[note_type], self.formats[note_type])
            self.notes[note_type][anchor] = (text, note)
            return anchor, text
        return None, None

    def __iter__(self) -> Iterator[tuple[str, str, Note]]:
        # Footnotes come before endnotes, since they are numbered
        # independently. Converting the yielded notes can add new notes, when
        # a note references another note, so keep going until all notes have
        # been yielded.
        done: set[str] = set()
        while pending := [(anchor, text, note) for notes in self.notes.values() for anchor, (text, note) in notes.items() if anchor not in done]:
            for anchor, text, note in pending:
                done.add(anchor)
                yield anchor, text, note

    @property
    def has_notes(self) -> bool:
        return any(self.notes.values())
