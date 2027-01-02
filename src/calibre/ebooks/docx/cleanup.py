#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import os
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Iterable

    from lxml.html import HtmlElement

    from calibre.ebooks.docx.names import XPathFunc
    from calibre.ebooks.docx.styles import Styles
    from calibre.utils.logging import Log

NBSP = '\xa0'


def mergeable(previous: HtmlElement, current: HtmlElement) -> bool:
    if previous.tail or current.tail:
        return False
    if previous.get('class', None) != current.get('class', None):
        return False
    if current.get('id', False):
        return False
    for attr in ('style', 'lang', 'dir'):
        if previous.get(attr) != current.get(attr):
            return False
    try:
        return next(previous.itersiblings()) is current
    except StopIteration:
        return False


def append_text(parent: HtmlElement, text: str) -> None:
    if len(parent) > 0:
        parent[-1].tail = (parent[-1].tail or '') + text
    else:
        parent.text = (parent.text or '') + text


def merge(parent: HtmlElement, span: HtmlElement) -> None:
    if span.text:
        append_text(parent, span.text)
    for child in span:
        parent.append(child)
    if span.tail:
        append_text(parent, span.tail)
    span_parent = span.getparent()
    assert span_parent is not None  # spans are always inside the body
    span_parent.remove(span)


def merge_run(run: list[HtmlElement]) -> None:
    parent = run[0]
    for span in run[1:]:
        merge(parent, span)


def liftable(css: Iterable[str]) -> bool:
    # A <span> is liftable if all its styling would work just as well if it is
    # specified on the parent element.
    prefixes = {x.partition('-')[0] for x in css}
    return not (prefixes - {'text', 'font', 'letter', 'color', 'background'})


def add_text(elem: HtmlElement, attr: str, text: str) -> None:
    old = getattr(elem, attr) or ''
    setattr(elem, attr, old + text)


def lift(span: HtmlElement) -> None:
    # Replace an element by its content (text, children and tail)
    parent = span.getparent()
    assert parent is not None  # spans are always inside the body
    idx = parent.index(span)
    try:
        last_child = span[-1]
    except IndexError:
        last_child = None

    if span.text:
        if idx == 0:
            add_text(parent, 'text', span.text)
        else:
            add_text(parent[idx - 1], 'tail', span.text)

    for child in reversed(span):
        parent.insert(idx, child)
    parent.remove(span)

    if span.tail:
        if last_child is None:
            if idx == 0:
                add_text(parent, 'text', span.tail)
            else:
                add_text(parent[idx - 1], 'tail', span.tail)
        else:
            add_text(last_child, 'tail', span.tail)


def before_count(root: HtmlElement, tag: HtmlElement, limit: int = 10) -> int | None:
    body = root.xpath('//body[1]')
    if not body:
        return limit
    for ans, elem in enumerate(body[0].iterdescendants()):
        if elem is tag:
            return ans
        if ans >= limit:
            return limit


def wrap_contents(tag_name: str, elem: HtmlElement) -> None:
    wrapper = elem.makeelement(tag_name)
    wrapper.text, elem.text = elem.text, ''
    for child in elem:
        elem.remove(child)
        wrapper.append(child)
    elem.append(wrapper)


def cleanup_markup(log: Log, root: HtmlElement, styles: Styles, dest_dir: str, detect_cover: bool, XPath: XPathFunc, uuid: str) -> str | None:
    # Apply vertical-align
    for span in root.xpath('//span[@data-docx-vert]'):
        wrap_contents(span.attrib.pop('data-docx-vert'), span)

    for span in root.xpath(f'//*[@data-noteref-container="{uuid}"]'):
        span.attrib.pop('data-noteref-container')
        parent = span.getparent()
        idx = parent.index(span)
        if idx + 1 < len(parent) and len(ns := parent[idx + 1]) and hasattr(ns, 'get') and ns.get('data-noteref-container'):
            if len(span) and not span[-1].tail:
                span[-1].tail = '\xa0'

    # Move <hr>s outside paragraphs, if possible.
    pancestor = XPath('|'.join(f'ancestor::{x}[1]' for x in ('p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6')))
    for hr in root.xpath('//span/hr'):
        p = pancestor(hr)
        if p:
            p = p[0]
            # A rule can be the last element and still have text after it,
            # either in its own tail or in the tail of an enclosing span.
            node = hr
            while node is not p and node.getnext() is None and not (node.tail or '').strip(' \t\r\n'):
                node = node.getparent()
            if node is p:
                parent = p.getparent()
                idx = parent.index(p)
                parent.insert(idx + 1, hr)
                hr.tail = '\n\t'

    # An <hr> is not allowed inside a <p>, HTML parsers close the paragraph when
    # they encounter one, so the text after it loses the paragraph's formatting.
    # Use a <div> for paragraphs that still contain rules.
    for p in root.xpath('/descendant::p[descendant::hr]'):
        p.tag = 'div'

    # Merge consecutive spans that have the same styling
    current_run: list[HtmlElement] = []
    for span in root.xpath('//span'):
        if not current_run:
            current_run.append(span)
        else:
            last = current_run[-1]
            if mergeable(last, span):
                current_run.append(span)
            else:
                if len(current_run) > 1:
                    merge_run(current_run)
                current_run = [span]
    if len(current_run) > 1:
        merge_run(current_run)

    # Process dir attributes
    class_map = dict(styles.classes.values())
    parents = ('p', 'div') + tuple(f'h{i}' for i in range(1, 7))
    # Not //* as libxml2 can take quadratic time to sort its results
    for parent in root.xpath('/descendant::*[({})]'.format(' or '.join(f'name()="{t}"' for t in parents))):
        # Ensure that children of rtl parents that are not rtl have an
        # explicit dir set. Also, remove dir from children if it is the same as
        # that of the parent.
        if len(parent):
            parent_dir = parent.get('dir')
            for child in parent.iterchildren('span'):
                child_dir = child.get('dir')
                if parent_dir == 'rtl' and child_dir != 'rtl':
                    child_dir = 'ltr'
                    child.set('dir', child_dir)
                if child_dir and child_dir == parent_dir:
                    child.attrib.pop('dir')

    # Remove unnecessary span tags that are the only child of a parent block
    # element
    # Not //* as libxml2 can take quadratic time to sort its results
    for parent in root.xpath('/descendant::*[({}) and count(span)=1]'.format(' or '.join(f'name()="{t}"' for t in parents))):
        if len(parent) == 1 and not parent.text and not parent[0].tail and not parent[0].get('id', None):
            # We have a block whose contents are entirely enclosed in a <span>
            span = parent[0]
            span_class = span.get('class', None)
            span_css = class_map.get(span_class, {})
            span_dir = span.get('dir')
            if liftable(span_css) and (not span_dir or span_dir == parent.get('dir')):
                pclass = parent.get('class', None)
                if span_class:
                    pclass = (pclass + ' ' + span_class) if pclass else span_class
                    parent.set('class', pclass)
                parent.text = span.text
                parent.remove(span)
                if span.get('lang'):
                    parent.set('lang', span.get('lang'))
                if span.get('dir'):
                    parent.set('dir', span.get('dir'))
                for child in span:
                    parent.append(child)

    # Make spans whose only styling is bold or italic into <b> and <i> tags
    for span in root.xpath('//span[@class and not(@style)]'):
        css = class_map.get(span.get('class', None), {})
        if len(css) == 1:
            if css == {'font-style': 'italic'}:
                span.tag = 'i'
                del span.attrib['class']
            elif css == {'font-weight': 'bold'}:
                span.tag = 'b'
                del span.attrib['class']

    # Get rid of <span>s that have no styling
    for span in root.xpath('//span[not(@class or @id or @style or @lang or @dir)]'):
        lift(span)

    # Convert <p><br style="page-break-after:always"> </p> style page breaks
    # into something the viewer will render as a page break
    for p in root.xpath('//p[br[@style="page-break-after:always"]]'):
        if len(p) == 1 and (not p[0].tail or not p[0].tail.strip()):
            p.remove(p[0])
            prefix = p.get('style', '')
            if prefix:
                prefix += '; '
            p.set('style', prefix + 'page-break-after:always')
            p.text = NBSP if not p.text else p.text

    if detect_cover:
        # Check if the first image in the document is possibly a cover
        img = root.xpath('//img[@src][1]')
        if img:
            img = img[0]
            path = os.path.join(dest_dir, img.get('src'))
            # img is inside body so before_count() returns an int
            if os.path.exists(path) and cast('int', before_count(root, img, limit=10)) < 5:
                from calibre.utils.imghdr import identify

                try:
                    with open(path, 'rb') as imf:
                        fmt, width, height = identify(imf)
                except Exception:
                    width, height, fmt = 0, 0, None
                del fmt
                try:
                    is_cover = 0.8 <= height / width <= 1.8 and height * width >= 160000
                except ZeroDivisionError:
                    is_cover = False
                if is_cover:
                    log.debug('Detected an image that looks like a cover')
                    img.getparent().remove(img)
                    return path
