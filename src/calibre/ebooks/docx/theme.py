#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lxml.etree import _Element

    from calibre.ebooks.docx.names import DOCXNamespace


SCRIPTS = {'ar': 'Arab', 'fa': 'Arab', 'ur': 'Arab', 'he': 'Hebr', 'th': 'Thai'}


class Theme:
    def __init__(self, namespace: DOCXNamespace) -> None:
        self.major_latin_font = 'Cambria'
        self.minor_latin_font = 'Calibri'
        self.major_cs_font = self.minor_cs_font = ''
        self.namespace = namespace

    def __call__(self, root: _Element, bidi_lang: str = '') -> None:
        script = SCRIPTS.get(bidi_lang.partition('-')[0].lower(), '')
        for fs in self.namespace.XPath('//a:fontScheme')(root):
            for mj in self.namespace.XPath('./a:majorFont')(fs):
                for l in self.namespace.XPath('./a:latin[@typeface]')(mj):
                    self.major_latin_font = l.get('typeface')
                self.major_cs_font = self.cs_font(mj, script)
            for mj in self.namespace.XPath('./a:minorFont')(fs):
                for l in self.namespace.XPath('./a:latin[@typeface]')(mj):
                    self.minor_latin_font = l.get('typeface')
                self.minor_cs_font = self.cs_font(mj, script)

    def cs_font(self, parent: _Element, script: str) -> str:
        for path in (f'./a:font[@script="{script}" and @typeface]', './a:cs[@typeface != ""]'):
            for elem in self.namespace.XPath(path)(parent):
                return elem.get('typeface')
        return ''

    def resolve_font_family(self, ff: str) -> str:
        if ff.startswith('|'):
            ff = ff[1:-1]
            major = ff.startswith('major')
            if ff.endswith('Bidi'):
                # Word uses Times New Roman if the theme has no complex script font
                return (self.major_cs_font if major else self.minor_cs_font) or 'Times New Roman'
            ff = self.major_latin_font if major else self.minor_latin_font
        return ff
