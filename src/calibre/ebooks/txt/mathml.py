#!/usr/bin/env python
# License: GPLv3 Copyright: 2027, Kovid Goyal <kovid at kovidgoyal.net>

import re
import unicodedata
from typing import TYPE_CHECKING

from calibre.ebooks.oeb.base import MATHML_NS, XHTML, barename

if TYPE_CHECKING:
    from collections.abc import Iterable

    from lxml.etree import _Element

    from calibre.ebooks.oeb.stylizer import Stylizer

TEX_ENCODINGS = ('application/x-tex', 'TeX', 'LaTeX')
TOKENS = ('mi', 'mn', 'mo', 'ms', 'mtext')
# The operators to put before the second and later children of an element
OPERATORS = {
    'mfrac': '/',
    'msub': '_',
    'msup': '^',
    'msubsup': '_^',
    'munder': '_',
    'mover': '^',
    'munderover': '_^',
}
# Accents used with <mover> and the corresponding combining characters
ACCENTS = {
    '^': '\u0302',
    'ˆ': '\u0302',
    '~': '\u0303',
    '˜': '\u0303',
    '¯': '\u0304',
    '‾': '\u0304',
    '-': '\u0304',
    '_': '\u0304',
    '˙': '\u0307',
    '.': '\u0307',
    '¨': '\u0308',
    'ˇ': '\u030c',
    '―': '\u0304',
    '→': '\u20d7',
}
UNDERLINES = tuple('_―¯‾')
RELATIONS = tuple('=≠≈≡<>≤≥∼→∈')
HIDDEN_FROM_SCREEN_READERS = 'descendant-or-self::*[@aria-hidden="true"]//text()[normalize-space() and not(ancestor::*[local-name()="svg"])]'
INVISIBLE_OPERATORS = dict.fromkeys(range(0x2061, 0x2065))


def MATHML(name: str) -> str:
    return f'{{{MATHML_NS}}}{name}'


def join(parts: Iterable[str]) -> str:
    return ' '.join(filter(None, parts))


def group(text: str) -> str:
    return f'({text})' if ' ' in text or re.search(r'.[/_^√]', text) else text


def scripts(children: list[str]) -> str:
    return ''.join(op + group(x) for op, x in zip('_^' * len(children), children) if x)


def linearize(elem: _Element) -> str:
    tag = barename(elem.tag)
    if tag in TOKENS:
        return ' '.join(str(elem.xpath('string()')).translate(INVISIBLE_OPERATORS).split())
    if tag in ('annotation', 'annotation-xml', 'mphantom'):
        return ''
    children = [linearize(x) for x in elem.iterchildren('*')]
    if tag in ('mover', 'munder') and len(children) == 2:
        base, mark = children
        accent = ACCENTS.get(mark) if tag == 'mover' else ('\u0332' if mark in UNDERLINES else '')
        if accent := accent or (mark if len(mark) == 1 and unicodedata.combining(mark) else ''):
            return (base if len(base) < 2 else f'({base})') + accent
    if tag == 'mtable' or (tag == 'mfrac' and re.match(r'0+(\.0*)?([a-z%]|$)', elem.get('linethickness', ''))):
        return '; '.join(children)
    if tag in OPERATORS and len(children) == len(OPERATORS[tag]) + 1:
        return group(children[0]) + ''.join(op + group(x) for op, x in zip(OPERATORS[tag], children[1:]) if x or tag == 'mfrac')
    if tag == 'mroot' and len(children) == 2:
        return f'{group(children[0])}^(1/{group(children[1])})'
    if tag == 'mmultiscripts' and children:
        tags = [barename(x.tag) for x in elem.iterchildren('*')]
        i = tags.index('mprescripts') if 'mprescripts' in tags else len(tags)
        return join((scripts(children[i + 1 :]), group(children[0]) + scripts(children[1:i])))
    if tag in ('mtr', 'mlabeledtr'):
        return ''.join((', ' if i and not x.startswith(RELATIONS) else ' ') + x for i, x in enumerate(children)).strip()
    if tag == 'mfenced':
        seps = ''.join(elem.get('separators', ',').split())
        text = ''.join((seps[min(i, len(seps)) - 1] if i and seps else ' ') + x for i, x in enumerate(children))
        return elem.get('open', '(') + text.strip() + elem.get('close', ')')
    text = join(children)
    return '√' + group(text) if tag == 'msqrt' else text


def math_as_text(math: _Element) -> str:
    if alttext := ' '.join(math.get('alttext', '').split()):
        return alttext
    children = tuple(math.iterchildren('*'))
    if len(children) == 1 and children[0].tag == MATHML('semantics'):
        for annotation in children[0].iterchildren(MATHML('annotation')):
            if annotation.get('encoding') in TEX_ENCODINGS and (tex := ' '.join((annotation.text or '').split())):
                return tex
    return re.sub(r'(?<=[(\[{]) | (?=[)\]},;])', '', linearize(math))


def has_visual_copy(math: _Element, stylizer: Stylizer) -> bool:
    """KaTeX and MathJax add MathML for screen readers next to the HTML that
    displays the formula, which is used if it has text and is not just an image
    or elements with the characters in their CSS."""
    parent = math.getparent()
    container = None if parent is None else parent.getparent()
    if container is None or barename(parent.tag) not in ('span', 'mjx-assistive-mml') or barename(container.tag) not in ('span', 'mjx-container'):
        return False
    if len(parent) != 1 or (parent.text or '').strip() or (math.tail or '').strip():
        return False

    def is_copy(elem: _Element | None, text_between: str | None) -> bool:
        if elem is None or (text_between or '').strip() or not elem.xpath(HIDDEN_FROM_SCREEN_READERS):
            return False
        style = stylizer.style(elem)
        return style['display'] != 'none' and style['visibility'] != 'hidden'

    previous = parent.getprevious()
    return is_copy(previous, None if previous is None else previous.tail) or is_copy(parent.getnext(), parent.tail)


def replace_math_with_text(root: _Element, stylizer: Stylizer) -> None:
    """Replace MathML formulas with HTML elements containing their text, which
    is the alttext or TeX source of the formula, if present."""
    for math in tuple(root.iterdescendants(MATHML('math'))):
        # Inline styles are not applied to MathML elements
        hidden = re.search(r'display\s*:\s*none|visibility\s*:\s*hidden', math.get('style', '')) is not None
        text, tail = '' if hidden or has_visual_copy(math, stylizer) else math_as_text(math), math.tail
        tag = 'span'
        if text and math.get('display') == 'block':
            # A block would end the list item or heading in Textile
            if next(math.iterancestors(*map(XHTML, ('li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'))), None) is None:
                tag = 'div'
            else:
                text = f' {text} '
        del math[:]
        math.tag = XHTML(tag)
        math.text, math.tail = text, tail
