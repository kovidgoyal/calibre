# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

import os
import posixpath
import re
from itertools import cycle
from typing import IO, TYPE_CHECKING

from calibre.customize.conversion import InputFormatPlugin, OptionRecommendation
from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.metadata.opf2 import OPF
    from calibre.ebooks.oeb.base import OEBBook
    from calibre.utils.logging import Log

ADOBE_OBFUSCATION = 'http://ns.adobe.com/pdf/enc#RC'
IDPF_OBFUSCATION = 'http://www.idpf.org/2008/embedding'


def decrypt_font_data(key: bytes, data: bytes, algorithm: str) -> bytes:
    is_adobe = algorithm == ADOBE_OBFUSCATION
    crypt_len = 1024 if is_adobe else 1040
    crypt = bytearray(data[:crypt_len])
    key_bytes = cycle(iter(bytearray(key)))
    decrypt = bytes(bytearray(x ^ next(key_bytes) for x in crypt))
    return decrypt + data[crypt_len:]


def decrypt_font(key: bytes, path: str, algorithm: str) -> None:
    with open(path, 'r+b') as f:
        data = decrypt_font_data(key, f.read(), algorithm)
        f.seek(0), f.truncate(), f.write(data)


class EPUBInput(InputFormatPlugin):
    name = 'EPUB Input'
    author = 'Kovid Goyal'
    description = _('Convert EPUB files (.epub) to HTML')
    file_types = {'epub', 'kepub'}
    output_encoding = None
    commit_name = 'epub_input'

    recommendations = {('page_breaks_before', '/', OptionRecommendation.MED)}

    def process_encryption(self, encfile: str, opf: OPF, log: Log) -> bool:
        import hashlib
        import uuid

        from lxml import etree

        from calibre.utils.filenames import is_existing_subpath

        idpf_key = opf.raw_unique_identifier
        if idpf_key:
            idpf_key = re.sub(r'[ \t\r\n]', '', idpf_key)
            idpf_key = hashlib.sha1(idpf_key.encode('utf-8')).digest()
        key = None
        for item in opf.identifier_iter():
            scheme = None
            for xkey in item.attrib.keys():
                if xkey.endswith('scheme'):
                    scheme = item.get(xkey)
            if (scheme and scheme.lower() == 'uuid') or (item.text and item.text.startswith('urn:uuid:')):
                try:
                    key = item.text.rpartition(':')[-1]  # ty: ignore[missing-union-attribute] None is handled by the except clause
                    key = uuid.UUID(key).bytes
                except Exception:
                    import traceback

                    traceback.print_exc()
                    key = None

        try:
            root = etree.parse(encfile)
            base = os.path.dirname(encfile)
            container_base = os.path.dirname(base)
            for em in root.xpath('descendant::*[contains(name(), "EncryptionMethod")]'):
                algorithm = em.get('Algorithm', '')
                if algorithm not in {ADOBE_OBFUSCATION, IDPF_OBFUSCATION}:
                    return False
                cr = em.getparent().xpath('descendant::*[contains(name(), "CipherReference")]')[0]
                uri = cr.get('URI')
                path = os.path.abspath(os.path.join(base, '..', *uri.split('/')))
                tkey = key if algorithm == ADOBE_OBFUSCATION else idpf_key
                if tkey and is_existing_subpath(path, container_base):
                    self._encrypted_font_uris.append(uri)
                    decrypt_font(tkey, path, algorithm)  # ty: ignore[invalid-argument-type] a truthy idpf_key has been converted to bytes
            return True
        except Exception:
            import traceback

            traceback.print_exc()
        return False

    def set_guide_type(self, opf: OPF, gtype: str, href: str | None = None, title: str = '') -> _Element | None:
        # Set the specified guide entry
        for elem in list(opf.iterguide()):
            if elem.get('type', '').lower() == gtype:
                elem.getparent().remove(elem)  # ty: ignore[missing-union-attribute] OPF guide entries always have a parent

        if href is not None:
            t = opf.create_guide_item(gtype, title, href)
            for guide in opf.root.xpath('./*[local-name()="guide"]'):
                guide.append(t)
                return
            guide = opf.create_guide_element()
            opf.root.append(guide)
            guide.append(t)
            return t

    def without_fragment(self, opf: OPF, href: str) -> str:
        """The OPF class unquotes hrefs, so a # in an href is not a fragment
        if it is in the name of a file in the manifest."""
        if '#' not in href or any(x.get('href') == href for x in opf.itermanifest()):
            return href
        return href.rpartition('#')[0]

    def rationalize_cover3(self, opf: OPF, log: Log) -> str | None:
        """If there is a reference to the cover/titlepage via manifest properties, convert to
        entries in the <guide> so that the rest of the pipeline picks it up."""
        from calibre.ebooks.metadata.opf3 import items_with_property
        from calibre.ebooks.oeb.spine_fallback import can_wrap
        from calibre.utils.localization import __

        removed = guide_titlepage_href = guide_titlepage_id = None

        # Look for titlepages incorrectly marked in the <guide> as covers
        guide_cover, guide_elem = None, None
        for guide_elem in opf.iterguide():
            if guide_elem.get('type', '').lower() == 'cover':
                guide_cover = self.without_fragment(opf, guide_elem.get('href', ''))
                break
        if guide_cover:
            spine = list(opf.iterspine())
            if spine:
                idref = spine[0].get('idref', '')
                for x in opf.itermanifest():
                    if x.get('id') == idref and x.get('href') == guide_cover:
                        if not self.for_viewer and can_wrap(x.get('media-type') or '', wrap_svg=True):
                            # The cover is an image, not an HTML titlepage
                            return self.rationalize_cover2(opf, log)
                        guide_titlepage_href = guide_cover
                        guide_titlepage_id = idref
                        break

        raster_cover_href = opf.epub3_raster_cover or opf.raster_cover
        if raster_cover_href:
            self.set_guide_type(opf, 'cover', raster_cover_href, __('Cover image'))
        titlepage_id = titlepage_href = None
        for item in items_with_property(opf.root, 'calibre:title-page'):
            tid, href = item.get('id'), item.get('href')
            if href and tid:
                titlepage_id, titlepage_href = tid, href
                break
        if titlepage_href is None:
            titlepage_href, titlepage_id = guide_titlepage_href, guide_titlepage_id
        if titlepage_href is not None:
            self.set_guide_type(opf, 'titlepage', titlepage_href, __('Cover page'))
            spine = list(opf.iterspine())
            if len(spine) > 1:
                for item in spine:
                    if item.get('idref') == titlepage_id:
                        log('Found HTML cover', titlepage_href)
                        if self.for_viewer:
                            item.attrib.pop('linear', None)
                        else:
                            item.getparent().remove(item)  # ty: ignore[missing-union-attribute] spine items always have a parent
                            removed = titlepage_href
                        return removed

    def rationalize_cover2(self, opf: OPF, log: Log) -> str | None:
        '''Ensure that the cover information in the guide is correct. That
        means, at most one entry with type="cover" that points to a raster
        cover and at most one entry with type="titlepage" that points to an
        HTML titlepage.'''
        from calibre.ebooks.oeb.base import OPF
        from calibre.ebooks.oeb.spine_fallback import can_wrap
        from calibre.utils.localization import __

        removed = None
        from lxml import etree

        guide_cover, guide_elem = None, None
        for guide_elem in opf.iterguide():
            if guide_elem.get('type', '').lower() == 'cover':
                guide_cover = self.without_fragment(opf, guide_elem.get('href', ''))
                break
        if not guide_cover:
            raster_cover = opf.raster_cover
            if raster_cover:
                if guide_elem is None:
                    g = opf.root.makeelement(OPF('guide'))
                    opf.root.append(g)
                else:
                    g = guide_elem.getparent()
                guide_cover = raster_cover
                guide_elem = g.makeelement(OPF('reference'), attrib={'href': raster_cover, 'type': 'cover'})  # ty: ignore[missing-union-attribute] guide entries always have a parent
                g.append(guide_elem)  # ty: ignore[missing-union-attribute] guide entries always have a parent
            return
        spine = list(opf.iterspine())
        if not spine:
            return
        # Check if the cover specified in the guide is also
        # the first element in spine
        idref = spine[0].get('idref', '')
        manifest = list(opf.itermanifest())
        if not manifest:
            return
        elem = [x for x in manifest if x.get('id', '') == idref]
        if not elem or elem[0].get('href', None) != guide_cover:
            return
        cover_type = elem[0].get('media-type') or ''
        # An image cannot be used as an HTML titlepage
        is_image = not self.for_viewer and can_wrap(cover_type, wrap_svg=True)
        log('Found image cover in spine' if is_image else 'Found HTML cover', guide_cover)

        # Remove from spine as covers must be treated
        # specially
        if not self.for_viewer:
            if len(spine) == 1:
                log.warn('There is only a single spine item and it is marked as the cover. Removing cover marking.')
                for guide_elem in tuple(opf.iterguide()):
                    if guide_elem.get('type', '').lower() == 'cover':
                        guide_elem.getparent().remove(guide_elem)  # ty: ignore[missing-union-attribute] guide entries always have a parent
                return
            else:
                spine[0].getparent().remove(spine[0])  # ty: ignore[missing-union-attribute] spine items always have a parent
                removed = guide_cover
        else:
            # Ensure the cover is displayed as the first item in the book, some
            # epub files have it set with linear='no' which causes the cover to
            # display in the end
            spine[0].attrib.pop('linear', None)
            assert opf.spine is not None  # the OPF has a non-empty <spine>, so OPF.spine was populated
            opf.spine[0].is_linear = True
        # Ensure that the guide has a cover entry pointing to a raster cover
        # and a titlepage entry pointing to the html titlepage. The titlepage
        # entry will be used by the epub output plugin, the raster cover entry
        # by other output plugins.

        # Search for a raster cover identified in the OPF
        raster_cover = opf.raster_cover
        if raster_cover is None and is_image and can_wrap(cover_type):
            raster_cover = guide_cover

        # Set the cover guide entry
        assert guide_elem is not None
        if raster_cover is not None:
            guide_elem.set('href', raster_cover)
        else:
            # Render the titlepage to create a raster cover
            from calibre.ebooks import render_html_svg_workaround

            guide_elem.set('href', 'calibre_raster_cover.jpg')
            t = etree.SubElement(elem[0].getparent(), OPF('item'), href=guide_elem.get('href'), id='calibre_raster_cover')  # ty: ignore[no-matching-overload] manifest items always have a parent
            t.set('media-type', 'image/jpeg')
            from calibre.utils.filenames import is_existing_subpath

            if is_existing_subpath(guide_cover, os.getcwd()):
                renderer = render_html_svg_workaround(guide_cover, log, root=os.getcwd())
                if renderer is not None:
                    with open('calibre_raster_cover.jpg', 'wb') as f:
                        f.write(renderer)

        # Set the titlepage guide entry
        if not is_image:
            self.set_guide_type(opf, 'titlepage', guide_cover, __('Cover page'))
        return removed

    def find_opf(self) -> str | None:
        from calibre.utils.xml_parse import safe_xml_fromstring

        def attr(n: _Element, attr: str) -> str | None:
            for k, v in n.attrib.items():
                if k.endswith(attr):
                    return v

        from calibre.utils.filenames import is_existing_subpath, path_from_root

        try:
            with open('META-INF/container.xml', 'rb') as f:
                root = safe_xml_fromstring(f.read())
                for r in root.xpath('//*[local-name()="rootfile"]'):
                    if attr(r, 'media-type') != 'application/oebps-package+xml':
                        continue
                    path = attr(r, 'full-path')
                    if not path:
                        continue
                    try:
                        path = path_from_root(os.getcwd(), path, ignore_redundant_components=True)
                    except ValueError:
                        continue
                    if os.path.isfile(path) and is_existing_subpath(path, os.getcwd()):
                        return path
        except Exception:
            import traceback

            traceback.print_exc()

    def convert(self, stream: IO[bytes], options: Values, file_ext: str, log: Log, accelerators: dict[str, str]) -> str:
        from calibre import walk
        from calibre.ebooks import DRMError
        from calibre.ebooks.metadata.opf2 import OPF
        from calibre.ebooks.oeb.base import urlquote
        from calibre.utils.zipfile import ZipFile

        is_kepub = file_ext.lower() == 'kepub'
        try:
            zf = ZipFile(stream)
            zf.extractall(os.getcwd())
        except Exception:
            log.exception('EPUB appears to be invalid ZIP file, trying a more forgiving ZIP parser')
            from calibre.utils.localunzip import extractall

            stream.seek(0)
            extractall(stream)
        encfile = os.path.abspath(os.path.join('META-INF', 'encryption.xml'))
        opf = self.find_opf()
        if opf is None:
            for f in walk('.'):
                if f.lower().endswith('.opf') and '__MACOSX' not in f and not os.path.basename(f).startswith('.'):
                    opf = os.path.abspath(f)
                    break
        path = getattr(stream, 'name', 'stream')

        if opf is None:
            raise ValueError(f'{path} is not a valid EPUB file (could not find opf)')

        if is_kepub:
            self.unkepubify(path, opf, log)

        opf = os.path.relpath(opf, os.getcwd())
        parts = os.path.split(opf)
        opf = OPF(opf, os.path.dirname(os.path.abspath(opf)))

        self._encrypted_font_uris = []
        if os.path.exists(encfile):
            if not self.process_encryption(encfile, opf, log):
                raise DRMError(os.path.basename(path))
        self.encrypted_fonts = self._encrypted_font_uris

        if len(parts) > 1 and parts[0]:
            delta = '/'.join(parts[:-1]) + '/'

            def normpath(x: str) -> str:
                return posixpath.normpath(delta + elem.get('href'))  # ty: ignore[unsupported-operator] manifest and guide entries have an href

            for elem in opf.itermanifest():
                elem.set('href', normpath(elem.get('href')))  # ty: ignore[invalid-argument-type] manifest entries have an href
            for elem in opf.iterguide():
                elem.set('href', normpath(elem.get('href')))  # ty: ignore[invalid-argument-type] guide entries have an href

        f = self.rationalize_cover3 if opf.package_version >= 3.0 else self.rationalize_cover2
        self.removed_cover = f(opf, log)
        if self.removed_cover:
            self.removed_cover = urlquote(self.removed_cover)  # it is compared with quoted hrefs
            self.removed_items_to_ignore = (self.removed_cover,)
        epub3_nav = opf.epub3_nav
        if epub3_nav is not None:
            self.convert_epub3_nav(epub3_nav, opf, log, options)

        for x in opf.itermanifest():
            if x.get('media-type', '') == 'application/x-dtbook+xml':
                raise ValueError('EPUB files with DTBook markup are not supported')

        not_for_spine = set()
        manifest_by_id: dict[str, _Element] = {}
        for y in opf.itermanifest():
            id_ = y.get('id', None)
            if id_:
                manifest_by_id[id_] = y
                mt = y.get('media-type', None)
                if mt in {
                    'application/vnd.adobe-page-template+xml',
                    'application/vnd.adobe.page-template+xml',
                    'application/adobe-page-template+xml',
                    'application/adobe.page-template+xml',
                    'application/text',
                }:
                    not_for_spine.add(id_)
                ext = y.get('href', '').rpartition('.')[-1].lower()
                if mt == 'text/plain' and ext in {'otf', 'ttf'}:
                    # some epub authoring software sets font mime types to
                    # text/plain
                    not_for_spine.add(id_)
                    y.set('media-type', 'application/font')

        self.quote_hrefs(opf)
        self.replace_non_html_spine_items(opf, manifest_by_id, log)

        seen = set()
        for x in list(opf.iterspine()):
            ref = x.get('idref', None)
            if not ref or ref in not_for_spine or ref in seen:
                x.getparent().remove(x)  # ty: ignore[missing-union-attribute] spine items always have a parent
                continue
            seen.add(ref)

        if len(list(opf.iterspine())) == 0:
            raise ValueError('No valid entries in the spine of this EPUB')

        with open('content.opf', 'wb') as nopf:
            nopf.write(opf.render())

        return os.path.abspath('content.opf')

    def quote_hrefs(self, opf: OPF) -> None:
        """The OPF class unquotes hrefs, turning them into file paths. Quote the
        characters that are special in an href again, so that, for example, a #
        in a file name is not read as the start of a fragment."""
        from calibre.ebooks.oeb.base import unquote_opf_href, urlquote

        def quote(path: str) -> str:
            return unquote_opf_href(urlquote(path.replace(os.sep, '/')))

        for elem in opf.iterguide():
            href = elem.get('href', '')
            path = self.without_fragment(opf, href)
            if os.path.isfile(path):  # hrefs created from EPUB 3 landmarks are already quoted
                elem.set('href', quote(path) + href[len(path) :])
        for elem in opf.itermanifest():
            href = elem.get('href', '')
            if os.path.isfile(href) and not os.path.isabs(href):  # it could also be a URL
                elem.set('href', quote(href))

    def replace_non_html_spine_items(self, opf: OPF, manifest_by_id: dict[str, _Element], log: Log) -> None:
        """Replace spine items that are not HTML documents, such as images,
        with their HTML fallback, or a generated page displaying the image if
        there is no fallback. EPUB 3 allows such spine items, however, the rest
        of calibre only supports HTML documents in the spine, except for the
        viewer, which also supports SVG images. Hyperlinks and Table of
        Contents entries are redirected to the replacements using the manifest
        fallback, see spine_redirects(). Must be run with the
        hrefs in the OPF relative to the current directory."""
        from lxml import etree

        from calibre.ebooks.oeb.base import SVG, SVG_MIME, urlunquote
        from calibre.ebooks.oeb.spine_fallback import (
            SVGTooLarge,
            can_wrap,
            html_fallback,
            image_page_href,
            image_page_html,
            needs_replacement,
            parse_svg,
            prepare_svg_for_img_tag,
        )
        from calibre.utils.filenames import is_existing_subpath
        from calibre.utils.xml_parse import safe_xml_fromstring

        wrap_svg = not self.for_viewer
        spine = opf.iterspine()
        to_replace: list[tuple[_Element, _Element]] = []
        for itemref in spine:
            item = manifest_by_id.get(itemref.get('idref') or '')
            if item is not None and needs_replacement(item.get('media-type') or '', bool(item.get('fallback')), wrap_svg):
                to_replace.append((itemref, item))
        if not to_replace:
            return

        def lookup(item_id: str) -> tuple[str, str | None] | None:
            item = manifest_by_id.get(item_id)
            return None if item is None else (item.get('media-type') or '', item.get('fallback'))

        spine_ids = {x.get('idref') for x in spine}
        used_hrefs = {(x.get('href') or '').lower() for x in opf.itermanifest()}

        def href_exists(href: str) -> bool:
            return href.lower() in used_hrefs or os.path.lexists(urlunquote(href))

        def add_manifest_item(after: _Element, base_id: str, href: str, media_type: str) -> str:
            item_id, c = base_id, 0
            while item_id in manifest_by_id:
                c += 1
                item_id = f'{base_id}{c}'
            new_item = after.makeelement(after.tag, attrib={'id': item_id, 'href': href, 'media-type': media_type})
            new_item.tail = after.tail
            after.addnext(new_item)
            manifest_by_id[item_id] = new_item
            used_hrefs.add(href.lower())
            return item_id

        replaced: dict[str, str] = {}
        for itemref, item in to_replace:
            item_id = itemref.get('idref') or ''
            if item_id in replaced:  # duplicate entries in the spine are removed later
                itemref.set('idref', replaced[item_id])
                continue
            href = item.get('href') or ''
            media_type = item.get('media-type') or ''
            fallback_id = html_fallback(item_id, lookup)
            if fallback_id is not None and fallback_id not in spine_ids:
                log(f'Replacing the spine item {href} with its fallback: {manifest_by_id[fallback_id].get("href")}')
                itemref.set('idref', fallback_id)
                spine_ids.add(fallback_id)
                replaced[item_id] = fallback_id
                continue
            # The fallback, if any, is already in the spine, so wrap the image instead
            if not can_wrap(media_type, wrap_svg) or not href or href.startswith(('/', '../')) or ':' in href:
                log.warn(f'The spine item {href} is not an HTML document and has no usable HTML fallback')
                continue
            image_href = href
            if media_type.lower() == SVG_MIME:
                path = urlunquote(href)
                try:
                    if not is_existing_subpath(path, os.getcwd()):
                        log.warn(f'The SVG image {href} in the spine is not in the book')
                        continue
                    with open(path, 'rb') as f:
                        svg = parse_svg(f.read())
                except (LookupError, OSError, SyntaxError, ValueError) as err:
                    log.warn(f'Failed to read the SVG image {href} in the spine with error: {err}')
                    continue
                if svg is None or svg.tag != SVG('svg'):
                    log.warn(f'The spine item {href} is not an SVG image')
                    continue
                try:
                    if prepare_svg_for_img_tag(svg, path, os.getcwd()):
                        raw = etree.tostring(svg, encoding='utf-8', xml_declaration=True, with_tail=False)
                        safe_xml_fromstring(raw, recover=False)  # the parser limits the size of attributes and text
                        # Use a copy as the original could also be used elsewhere in the book, where links in it work
                        image_href = image_page_href(href, href_exists, '.svg')
                        with open(urlunquote(image_href), 'wb') as f:
                            f.write(raw)
                        add_manifest_item(item, 'calibre_svg_image', image_href, SVG_MIME)
                except SVGTooLarge, SyntaxError:
                    log.warn(f'The files used by the SVG image {href} are too large to embed in it')
            page_href = image_page_href(href, href_exists)
            title = urlunquote(posixpath.splitext(posixpath.basename(href))[0])
            html = image_page_html(posixpath.basename(image_href), title=title)
            with open(urlunquote(page_href), 'wb') as f:
                f.write(html.encode('utf-8'))
            page_id = add_manifest_item(item, 'calibre_image_page', page_href, 'application/xhtml+xml')
            # Use the fallback mechanism to record the replacement so that links to the image can be redirected
            item.set('fallback', page_id)
            itemref.set('idref', page_id)
            spine_ids.add(page_id)
            replaced[item_id] = page_id
            log(f'Replacing the spine item {href} with a page displaying it')

    def unkepubify(self, path: str, opf: str, log: Log) -> None:
        from calibre.ebooks.oeb.polish.container import Container
        from calibre.ebooks.oeb.polish.errors import drm_message
        from calibre.ebooks.oeb.polish.kepubify import check_for_kobo_drm, unkepubify_container

        container = Container(os.getcwd(), opf, log)
        if self.for_viewer:
            log('Checking for Kobo DRM...')
            with drm_message(_('The file {} is locked with DRM. It cannot be viewed').format(path)):
                check_for_kobo_drm(container)
        else:
            log('Removing Kobo markup...')
            with drm_message(_('The file {} is locked with DRM. It cannot be converted').format(path)):
                unkepubify_container(container)
                container.commit()

    def landmarks_to_guide(self, root: _Element, nav_path: str, opf: OPF, log: Log) -> None:
        # The rest of the conversion pipeline uses only the OPF guide, so
        # replace guide entries with the landmarks from the EPUB 3 nav. Landmark
        # types with no equivalent guide type use custom guide types, see
        # https://bugs.launchpad.net/bugs/2172176
        from lxml import etree

        from calibre.ebooks.oeb.base import EPUB_NS, XHTML, urlquote, urlunquote
        from calibre.ebooks.oeb.polish.toc import navs_of_type
        from calibre.ebooks.oeb.polish.upgrade import guide_type_for_epubtype

        et = f'{{{EPUB_NS}}}type'
        base = urlquote(os.path.relpath(os.path.dirname(os.path.abspath(nav_path))).replace(os.sep, '/'))
        nav_href = urlquote(os.path.basename(nav_path))
        seen: dict[str, int] = {}
        for nav in navs_of_type(root, 'landmarks'):
            for a in nav.iterdescendants(XHTML('a')):
                href, epubtypes = a.get('href'), (a.get(et) or '').split()
                if not href or not epubtypes:
                    continue
                gtype = guide_type_for_epubtype(epubtypes[0])
                # The cover is handled by rationalize_cover3()
                if gtype == 'cover' or gtype in seen:
                    continue
                path, frag = href.partition('#')[::2]
                path = posixpath.normpath(posixpath.join(base, path or nav_href))
                if urlquote(urlunquote(path)) == getattr(self, 'removed_cover', None):
                    continue
                if not os.path.isfile(urlunquote(path)):
                    log.warn(f'Ignoring landmark of type {gtype} pointing to missing file: {href}')
                    continue
                seen[gtype] = len(seen)
                title = etree.tostring(a, method='text', encoding='unicode', with_tail=False).strip()
                self.set_guide_type(opf, gtype, f'{path}#{frag}' if frag else path, title)
        # Put the landmarks first, in their original order
        refs = sorted((r for r in opf.iterguide() if r.get('type') in seen), key=lambda r: seen[r.get('type')])  # ty: ignore[invalid-argument-type] only entries with a type in seen are sorted
        for i, r in enumerate(refs):
            r.getparent().insert(i, r)  # ty: ignore[missing-union-attribute] guide entries always have a parent

    def convert_epub3_nav(self, nav_path: str, opf: OPF, log: Log, opts: Values) -> None:
        from tempfile import NamedTemporaryFile

        from lxml import etree

        from calibre.ebooks.chardet import xml_to_unicode
        from calibre.ebooks.oeb.base import NCX, NCX_MIME, XHTML, serialize, urlquote, urlunquote
        from calibre.ebooks.oeb.polish.parsing import parse
        from calibre.ebooks.oeb.polish.toc import first_child, navs_of_type
        from calibre.utils.filenames import is_existing_subpath
        from calibre.utils.xml_parse import safe_xml_fromstring

        if not is_existing_subpath(nav_path, os.getcwd()):
            log.warn(f'Ignoring EPUB 3 nav document {nav_path!r} as it is outside the book')
            return
        with open(nav_path, 'rb') as f:
            raw = f.read()
        raw = xml_to_unicode(raw, strip_encoding_pats=True, assume_utf8=True)[0]
        root = parse(raw, log=log)
        self.landmarks_to_guide(root, nav_path, opf, log)
        ncx = safe_xml_fromstring('<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="eng"><navMap/></ncx>')
        navmap = ncx[0]
        bn = urlquote(os.path.basename(nav_path))

        def add_from_li(li: _Element, parent: _Element) -> _Element:
            href = text = None
            for x in li.iterchildren(XHTML('a'), XHTML('span')):
                text = (
                    etree.tostring(x, method='text', encoding='unicode', with_tail=False).strip() or ' '.join(x.xpath('descendant-or-self::*/@title')).strip()
                )
                href = x.get('href')
                if href:
                    if href.startswith('#'):
                        href = bn + href
                break
            np = parent.makeelement(NCX('navPoint'))
            parent.append(np)
            np.append(np.makeelement(NCX('navLabel')))
            np[0].append(np.makeelement(NCX('text')))
            np[0][0].text = text
            if href:
                np.append(np.makeelement(NCX('content'), attrib={'src': href}))
            return np

        def process_nav_node(node: _Element, toc_parent: _Element) -> None:
            for li in node.iterchildren(XHTML('li')):
                child = add_from_li(li, toc_parent)
                ol = first_child(li, XHTML('ol'))
                if child is not None and ol is not None:
                    process_nav_node(ol, child)

        for nav in navs_of_type(root, 'toc'):
            ol = first_child(nav, XHTML('ol'))
            if ol is not None:
                process_nav_node(ol, navmap)
                break
        else:
            return

        with NamedTemporaryFile(suffix='.ncx', dir=os.path.dirname(nav_path), delete=False) as f:
            f.write(etree.tostring(ncx, encoding='utf-8'))
        ncx_href = os.path.relpath(f.name, os.getcwd()).replace(os.sep, '/')
        ncx_id = opf.create_manifest_item(ncx_href, NCX_MIME, append=True).get('id')
        for spine in opf.root.xpath('//*[local-name()="spine"]'):
            spine.set('toc', ncx_id)
        opts.epub3_nav_href = urlquote(os.path.relpath(nav_path).replace(os.sep, '/'))
        opts.epub3_nav_parsed = root
        if getattr(self, 'removed_cover', None):
            changed = False
            base_path = os.path.dirname(nav_path)
            for elem in root.xpath('//*[@href]'):
                href, frag = elem.get('href').partition('#')[::2]
                link_path = os.path.relpath(os.path.join(base_path, urlunquote(href)), base_path)
                abs_href = urlquote(link_path.replace(os.sep, '/'))
                if abs_href == self.removed_cover:
                    changed = True
                    elem.set('data-calibre-removed-titlepage', '1')
            if changed:
                with open(nav_path, 'wb') as f:
                    f.write(serialize(root, 'application/xhtml+xml'))

    def postprocess_book(self, oeb: OEBBook, opts: Values, log: Log) -> None:
        rc = getattr(self, 'removed_cover', None)
        if rc:
            cover_toc_item = None
            for item in oeb.toc.iterdescendants():
                if item.href and item.href.partition('#')[0] == rc:
                    cover_toc_item = item
                    break
            spine = {x.href for x in oeb.spine}
            if cover_toc_item is not None and cover_toc_item not in spine:
                # ad-hoc attribute, read via getattr() in plumber.py and oeb/transforms/cover.py
                oeb.toc.item_that_refers_to_cover = cover_toc_item


def find_tests() -> unittest.TestSuite:
    import unittest

    from calibre import CurrentDir
    from calibre.ptempfile import TemporaryDirectory

    class EPUBInputTest(unittest.TestCase):
        def test_opf_path_in_container(self) -> None:
            with TemporaryDirectory() as tdir:
                book = os.path.join(tdir, 'book')
                for path in ('book/META-INF', 'book/OEBPS'):
                    os.makedirs(os.path.join(tdir, path))
                for path in ('outside.opf', 'book/OEBPS/content.opf'):
                    with open(os.path.join(tdir, path), 'wb') as f:
                        f.write(b'<package/>')

                def find_opf(full_path: str) -> str | None:
                    with open('META-INF/container.xml', 'w', encoding='utf-8') as f:
                        f.write(f'<container><rootfiles><rootfile full-path="{full_path}" media-type="application/oebps-package+xml"/></rootfiles></container>')
                    ans = EPUBInput(None).find_opf()
                    return None if ans is None else os.path.relpath(ans, os.getcwd()).replace(os.sep, '/')

                with CurrentDir(book):
                    for q in ('OEBPS/content.opf', './OEBPS/content.opf', 'OEBPS/./content.opf', 'OEBPS//content.opf'):
                        with self.subTest(path=q):
                            self.assertEqual(find_opf(q), 'OEBPS/content.opf')
                    outside = os.path.join(tdir, 'outside.opf')
                    for q in ('../outside.opf', './../outside.opf', 'OEBPS/./../../outside.opf', outside, './' + outside, 'OEBPS', './OEBPS', './OEBPS/'):
                        with self.subTest(path=q):
                            self.assertIsNone(find_opf(q))

    return unittest.defaultTestLoader.loadTestsFromTestCase(EPUBInputTest)
