#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

from typing import TYPE_CHECKING

from calibre.ebooks.docx.footnotes import NoteNumbering

if TYPE_CHECKING:
    from lxml.etree import _Element

    from calibre.ebooks.docx.names import DOCXNamespace


class Settings:
    def __init__(self, namespace: DOCXNamespace) -> None:
        self.default_tab_stop = 720 / 20
        self.bidi_lang = ''
        self.namespace = namespace
        self.footnote_numbering = NoteNumbering()
        self.endnote_numbering = NoteNumbering()

    def __call__(self, root: _Element) -> None:
        for dts in self.namespace.XPath('//w:defaultTabStop[@w:val]')(root):
            try:
                self.default_tab_stop = int(self.namespace.get(dts, 'w:val', '')) / 20
            except ValueError, TypeError, AttributeError:
                pass
        for lang in self.namespace.XPath('//w:themeFontLang[@w:bidi]')(root):
            self.bidi_lang = self.namespace.get(lang, 'w:bidi', '')
        self.footnote_numbering = NoteNumbering.from_elements(self.namespace, (root,), 'footnote')
        self.endnote_numbering = NoteNumbering.from_elements(self.namespace, (root,), 'endnote')
