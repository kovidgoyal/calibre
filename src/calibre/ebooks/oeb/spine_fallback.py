#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
EPUB 3 allows spine items that are not HTML documents (typically raster images)
as long as their manifest fallback chain ends in an HTML document. Such books
are produced especially for comics and manga, frequently without the required
fallback. The code here is shared between the e-book viewer and the conversion
pipeline for replacing such spine items with HTML documents.
"""

import os
import posixpath
from base64 import standard_b64encode
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from collections.abc import Callable
from collections.abc import Set as AbstractSet

from kgcss import replace_urls_in_text
from lxml import etree

from calibre import guess_type, prepare_string_for_xml
from calibre.ebooks.chardet import xml_to_unicode
from calibre.ebooks.oeb.base import CSS_MIME, OEB_DOCS, OEB_RASTER_IMAGES, SVG, SVG_MIME, XHTML, XLINK, XLINK_NS, rewrite_links, urldefrag, urlunquote
from calibre.ebooks.oeb.polish.utils import OEB_FONTS
from calibre.utils.cleantext import clean_xml_chars
from calibre.utils.filenames import is_existing_subpath
from calibre.utils.xml_parse import safe_xml_fromstring

#: Maps a manifest id to the (media_type, fallback_id) of the item with that
#: id, or None if no such item exists
type FallbackLookup = Callable[[str], tuple[str, str | None] | None]

#: Limits on the files embedded in an SVG image, see prepare_svg_for_img_tag()
MAX_EMBEDDED_SIZE = 32 * 1024 * 1024
MIN_EMBEDDED_FILE_SIZE = 4096
MAX_EMBED_DEPTH = 16

#: A page displaying an image scaled to fill the screen
IMAGE_PAGE_TEMPLATE = '''\
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en">
<head><title>{title}</title><style>
html, body, img {{ height: 100vh; display: block; margin: 0; padding: 0; border-width: 0; }}
img {{
    width: 100%; height: 100%;
    object-fit: contain;
    margin-left: auto; margin-right: auto;
    max-width: 100vw; max-height: 100vh;
    top: 50vh; transform: translateY(-50%);
    position: relative;
}}
body.cover-fill img {{ object-fit: fill; }}
</style></head><body><img src="{src}" alt=""/></body></html>
'''


def html_fallback(item_id: str, lookup: FallbackLookup) -> str | None:
    """Follow the manifest fallback chain of the item with the specified id,
    returning the id of the first HTML document in it or None if there is
    no HTML document in the chain. The item itself is not considered."""
    seen = {item_id}
    entry = lookup(item_id)
    while entry is not None:
        fallback_id = entry[1]
        if not fallback_id or fallback_id in seen:
            break
        seen.add(fallback_id)
        entry = lookup(fallback_id)
        if entry is not None and entry[0].lower() in OEB_DOCS:
            return fallback_id
    return None


def needs_replacement(media_type: str, has_fallback: bool, wrap_svg: bool = False) -> bool:
    """Whether a spine item of the specified media type should be replaced
    by its HTML fallback or a generated image page."""
    return media_type.lower() not in OEB_DOCS and (has_fallback or can_wrap(media_type, wrap_svg))


def can_wrap(media_type: str, wrap_svg: bool = False) -> bool:
    mt = media_type.lower()
    return mt in OEB_RASTER_IMAGES or (wrap_svg and mt == SVG_MIME)


def image_page_href(image_href: str, exists: Callable[[str], bool], ext: str = '.xhtml') -> str:
    """Return an unused href for the page displaying the image at
    image_href, or for a copy of the image, depending on ext, in the same directory as the image, so that the image can be
    referred to by its basename."""
    base = posixpath.splitext(image_href)[0]
    href = base + ext
    c = 0
    while exists(href):
        c += 1
        href = f'{base}-{c}{ext}'
    return href


def image_page_html(src: str, title: str = '') -> str:
    """HTML for a page that displays the image at the URL src, scaled to fill
    the screen while preserving its aspect ratio."""
    return IMAGE_PAGE_TEMPLATE.format(src=prepare_string_for_xml(src, True), title=prepare_string_for_xml(title))


class SVGTooLarge(ValueError):
    pass


def parse_svg(raw: bytes) -> etree._Element:
    return safe_xml_fromstring(clean_xml_chars(xml_to_unicode(raw, strip_encoding_pats=True, assume_utf8=True, resolve_entities=True)[0]))


def prepare_svg_for_img_tag(svg: etree._Element, svg_path: str, book_dir: str, max_size: int = MAX_EMBEDDED_SIZE) -> bool:
    """Embed the images, fonts and stylesheets that the SVG image refers to, as
    they are not loaded when the image is displayed by an <img> tag. Links do
    not work there either, so remove them. Returns True if the image was changed.
    Raises SVGTooLarge, leaving the image partially changed, if more than
    max_size bytes would have to be embedded."""
    embedded_size = 0

    def account_for(size: int) -> None:
        # Files that refer to the same file many times can otherwise expand
        # exponentially. The minimum limits the number of files that are read.
        nonlocal embedded_size
        embedded_size += max(size, MIN_EMBEDDED_FILE_SIZE)
        if embedded_size > max_size:
            raise SVGTooLarge(f'The files used by the SVG image {svg_path} are too large to embed in it')

    def read(url: str, referrers: tuple[str, ...]) -> tuple[str, bytes] | None:
        if len(referrers) > MAX_EMBED_DEPTH:
            return None
        try:
            href = urldefrag(url.strip())[0]
            if not href or ':' in href:
                return None
            path = os.path.normpath(os.path.join(os.path.dirname(referrers[-1]), urlunquote(href)))
            mt = guess_type(path)[0]
            if path in referrers or mt not in {CSS_MIME, SVG_MIME, *OEB_RASTER_IMAGES, *OEB_FONTS} or not is_existing_subpath(path, book_dir):
                return None
            account_for(os.path.getsize(path))
            with open(path, 'rb') as f:
                data = f.read()
        except SVGTooLarge:
            raise
        except OSError, ValueError:
            return None
        referrers = (*referrers, path)
        if mt == CSS_MIME:
            encoding = 'utf-16' if data.startswith((BOM_UTF16_LE, BOM_UTF16_BE)) else 'utf-8-sig'
            css = clean_xml_chars(data.decode(encoding, 'replace').replace('\f', '\n'))
            data = replace_urls_in_text(css, lambda u: as_data_url(u, referrers) or u).encode()
        elif mt == SVG_MIME:
            try:
                nested = parse_svg(data)
            except LookupError, SyntaxError, ValueError:
                return mt, data  # embed it as is
            if nested is not None and nested.tag == SVG('svg') and embed(nested, referrers):
                data = etree.tostring(nested, encoding='utf-8', xml_declaration=True, with_tail=False)
        return mt, data

    def as_data_url(url: str, referrers: tuple[str, ...]) -> str | None:
        if (ans := read(url, referrers)) is None:
            return None
        mt, data = ans
        account_for(len(data))
        charset = ';charset=utf-8' if mt == CSS_MIME else ''
        return f'data:{mt}{charset};base64,{standard_b64encode(data).decode()}'

    def embed(svg: etree._Element, referrers: tuple[str, ...]) -> bool:
        changed = False

        def replace_link(url: str) -> str:
            nonlocal changed
            if (ans := as_data_url(url, referrers)) is None:
                return url
            changed = True
            return ans

        for elem in svg.iter('*'):
            if (href := elem.attrib.pop('xlink:href', None)) is not None:  # the xlink namespace is not declared
                elem.set(XLINK('href'), href)
                changed = True
        if changed:
            etree.cleanup_namespaces(svg, top_nsmap={'xlink': XLINK_NS})  # Qt needs the prefix to be xlink
        for a in svg.iter(SVG('a'), XHTML('a'), XHTML('area')):
            for attr in ('href', XLINK('href')):
                if a.attrib.pop(attr, None) is not None:
                    changed = True
        rewrite_links(svg, replace_link)
        for pi in tuple(svg.itersiblings(etree.ProcessingInstruction, preceding=True)):
            if not isinstance(pi, etree._ProcessingInstruction) or pi.target != 'xml-stylesheet':
                continue
            attrs = pi.attrib
            if attrs.get('alternate') == 'yes':
                continue
            sheet = read(attrs.get('href') or '', referrers)
            if sheet is not None and sheet[0] == CSS_MIME:
                style = svg.makeelement(SVG('style'), type=CSS_MIME)
                if media := attrs.get('media'):
                    style.set('media', media)
                style.text = sheet[1].decode()
                svg.insert(0, style)
                changed = True
        return changed

    return embed(svg, (svg_path,))


def spine_redirects(
    candidates: dict[str, tuple[str, str]],
    lookup: FallbackLookup,
    id_to_key: Callable[[str], str | None],
    spine_keys: AbstractSet[str],
) -> dict[str, str]:
    """Given candidates, a mapping of manifest id to (key, media_type) for all
    manifest items that have a fallback, return a mapping of the key of every
    non-HTML item whose fallback chain ends in an HTML document in the spine
    to the key of that document. Used to redirect links to images that have
    been replaced in the spine. The key is whatever the caller uses to refer
    to files, for example a name or href."""
    ans: dict[str, str] = {}
    for item_id, (key, media_type) in candidates.items():
        if media_type.lower() in OEB_DOCS:
            continue
        target_id = html_fallback(item_id, lookup)
        if target_id is not None:
            target = id_to_key(target_id)
            if target is not None and target in spine_keys:
                ans[key] = target
    return ans
