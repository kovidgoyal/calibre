# License: GPLv3 Copyright: 2011, John Schember <john@nachtimwald.com>

from typing import TYPE_CHECKING

from lxml import etree

from calibre.ebooks.oeb.base import OEB_DOCS, XPath, barename
from calibre.utils.unsmarten import unsmarten_text

if TYPE_CHECKING:
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.conversion.plumber import OptionValues
    from calibre.ebooks.oeb.base import OEBBook


class UnsmartenPunctuation:
    def unsmarten(self, root: _Element) -> None:
        # Process all text except that inside <pre> elements
        stack = [root]
        while stack:
            elem = stack.pop()
            if elem.text:
                elem.text = unsmarten_text(elem.text)
            for child in elem:
                if child.tail:
                    child.tail = unsmarten_text(child.tail)
                if isinstance(child.tag, str) and barename(child.tag) != 'pre':
                    stack.append(child)

    def __call__(self, oeb: OEBBook, context: Values | OptionValues) -> None:
        bx = XPath('//h:body')
        for x in oeb.manifest.items:
            if x.media_type in OEB_DOCS:
                root = x.data
                assert isinstance(root, etree._Element)  # media_type is in OEB_DOCS
                for body in bx(root):
                    self.unsmarten(body)
