#!/usr/bin/env python
# License: GPL v3 Copyright: 2022, Kovid Goyal <kovid at kovidgoyal.net>

import contextlib
import os
import re
import sys
import unicodedata
from typing import TYPE_CHECKING

from lxml import etree

from calibre.customize.ui import plugin_for_input_format
from calibre.ebooks.conversion.archives import ARCHIVE_FMTS, unarchive
from calibre.ebooks.oeb.base import XPNSMAP, barename
from calibre.ebooks.oeb.iterator.book import extract_book
from calibre.ebooks.oeb.polish.container import Container as ContainerBase
from calibre.ebooks.oeb.polish.utils import BLOCK_TAG_NAMES
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.logging import default_log

if TYPE_CHECKING:
    from collections.abc import Iterator

    from lxml.etree import _Element

    from calibre.customize.conversion import InputFormatPlugin


class SimpleContainer(ContainerBase):
    tweak_mode = True


# BLOCK_TAG_NAMES is also used by the editor, so tags that matter only for
# separating words are added here
block_tags = BLOCK_TAG_NAMES | {
    'caption',
    'details',
    'dt',
    'figcaption',
    'figure',
    'footer',
    'form',
    'hr',
    'legend',
    'main',
    'nav',
    'search',
    'summary',
    'table',
    'tr',
}
skipped_tags = frozenset({'style', 'title', 'script', 'head', 'img', 'svg', 'math', 'rt', 'rp', 'rtc'})


def tag_to_text(tag: _Element) -> Iterator[str]:
    if tag.text:
        yield tag.text
    for child in tag:
        q = barename(child.tag).lower() if isinstance(child.tag, str) else ''
        if q == 'br':
            yield '\n'
        elif q and q not in skipped_tags:
            block = q in block_tags
            if block:
                yield '\n\n'
            yield from tag_to_text(child)
            if block:
                yield '\n\n'
        # A tail belongs to the parent and can start a new word after a block.
        if child.tail:
            yield child.tail


def html_to_text(root: _Element) -> Iterator[str]:
    pat = re.compile(r'\n{3,}')
    for body in root.xpath('h:body', namespaces=XPNSMAP):
        yield pat.sub(r'\n\n', ''.join(tag_to_text(body)).strip())


def to_text(container: ContainerBase, name: str) -> Iterator[str]:
    root = container.parsed(name)
    if isinstance(root, etree._Element):
        yield from html_to_text(root)


def is_fmt_ok(input_fmt: str) -> InputFormatPlugin | bool:
    input_fmt = input_fmt.upper()
    input_plugin = plugin_for_input_format(input_fmt)
    if not input_plugin:
        return False
    is_comic = bool(getattr(input_plugin, 'is_image_collection', False))
    if is_comic:
        return False
    return input_plugin


def pdftotext(path: str) -> str:
    import subprocess

    from calibre.ebooks.pdf.pdftohtml import PDFTOTEXT, popen
    from calibre.utils.cleantext import clean_ascii_chars

    cmd = [PDFTOTEXT] + '-enc UTF-8 -nodiag -eol unix'.split() + [os.path.basename(path), '-']
    p = popen(cmd, cwd=os.path.dirname(path), stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
    assert p.stdout is not None  # stdout=PIPE
    raw = p.stdout.read()
    p.stdout.close()
    if p.wait() != 0:
        return ''
    return clean_ascii_chars(raw).decode('utf-8', 'replace')


def can_extract_text(pathtoebook: str, input_fmt: str, exit_stack: contextlib.ExitStack) -> tuple[str, str]:
    if not pathtoebook:
        return pathtoebook, input_fmt
    if is_fmt_ok(input_fmt):
        return pathtoebook, input_fmt
    if input_fmt.lower() in ARCHIVE_FMTS:
        try:
            tdir = exit_stack.enter_context(TemporaryDirectory())
            pathtoebook, input_fmt = unarchive(pathtoebook, tdir)
            input_fmt = input_fmt.upper()
        except Exception:
            return '', input_fmt
        else:
            return pathtoebook, input_fmt
    return '', input_fmt


def is_fmt_extractable(input_fmt: str) -> bool:
    if is_fmt_ok(input_fmt):
        return True
    return input_fmt.lower() in ARCHIVE_FMTS


def extract_text(pathtoebook: str) -> str:
    input_fmt = pathtoebook.rpartition('.')[-1].upper()
    ans = ''
    input_plugin = is_fmt_ok(input_fmt)
    with contextlib.ExitStack() as exit_stack:
        pathtoebook, input_fmt = can_extract_text(pathtoebook, input_fmt, exit_stack)
        if not pathtoebook:
            return ans
        input_plugin = plugin_for_input_format(input_fmt)
        if input_fmt == 'PDF':
            ans = pdftotext(pathtoebook)
        else:
            tdir = exit_stack.enter_context(TemporaryDirectory())
            texts: list[str] = []
            book_fmt, opfpath, input_fmt = extract_book(pathtoebook, tdir, log=default_log)
            input_plugin = plugin_for_input_format(input_fmt)
            is_comic = bool(getattr(input_plugin, 'is_image_collection', False))
            if is_comic:
                return ''
            container = SimpleContainer(tdir, opfpath, default_log)
            for name, is_linear in container.spine_names:
                texts.extend(to_text(container, name))
            ans = '\n\n\n'.join(texts)
        return unicodedata.normalize('NFC', ans).replace('\u00ad', '')


def main(pathtoebook: str) -> None:
    text = extract_text(pathtoebook)
    with open(pathtoebook + '.txt', 'wb') as f:
        f.write(text.encode('utf-8'))


if __name__ == '__main__':
    main(sys.argv[-1])
