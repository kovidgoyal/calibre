#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import os
from collections import defaultdict
from queue import Empty, Queue
from threading import Thread
from typing import TYPE_CHECKING, cast
from urllib.parse import urlparse

from lxml import etree

from calibre import browser
from calibre.ebooks.oeb.base import OEB_DOCS, OEB_STYLES, SVG_MIME, XHTML_MIME, urlunquote
from calibre.ebooks.oeb.polish.check.base import ERROR, INFO, WARN, BaseError
from calibre.ebooks.oeb.polish.cover import get_raster_cover_name
from calibre.ebooks.oeb.polish.parsing import parse_html5
from calibre.ebooks.oeb.polish.replace import remove_links_to
from calibre.ebooks.oeb.polish.utils import OEB_FONTS, actual_case_for_name, case_mismatched_name, corrected_case_for_name, guess_type
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from collections.abc import Set as AbstractSet

    from lxml.etree import _Element

    from calibre.ebooks.oeb.polish.container import Container
    from calibre.ebooks.oeb.polish.utils import FolderCaseMap

#: (name, href, lnum, col) of an external link
type ExternalLinkLocation = tuple[str, str, int | None, int | None]


class BadLink(BaseError):
    HELP = _('The resource pointed to by this link does not exist. You should either fix, or remove the link.')
    level = WARN


class FolderLink(BadLink):
    RULE_NAME = _('Link points to a folder')


class InvalidCharInLink(BadLink):
    RULE_NAME = _('Invalid character in link')
    HELP = _('Windows computers do not allow the : character in filenames. For maximum compatibility it is best to not use these in filenames/links to files.')


class MalformedURL(BadLink):
    RULE_NAME = _('Malformed URL')
    HELP = _('This URL could not be parsed.')
    level = ERROR


class CaseMismatch(BadLink):
    RULE_NAME = _('Case of link does not match case of file')

    def __init__(self, href: str, corrected_name: str, name: str, lnum: int | None, col: int | None) -> None:
        BadLink.__init__(self, _('The linked to resource {0} does not exist').format(href), name, line=lnum, col=col)
        self.HELP = _(
            'The case of the link {0} and the case of the actual file it points to {1}'
            ' do not agree. You should change either the case of the link or rename the file.'
        ).format(href, corrected_name)
        self.INDIVIDUAL_FIX = _('Change the case of the link to match the actual file')
        self.corrected_name = corrected_name
        self.href = href

    has_batch_fix = True

    def __call__(self, container: Container) -> bool:
        return self.fix_batch(container, (self,))

    @classmethod
    def fix_batch(cls, container: Container, errors: Sequence[CaseMismatch]) -> bool:
        # Map of file name -> {href: corrected href} for the links in that file
        replacements: dict[str, dict[str, str]] = {}
        for err in errors:
            frag = urlparse(err.href).fragment
            nhref = container.name_to_href(err.corrected_name, err.name)
            if frag:
                nhref += '#' + frag
            replacements.setdefault(err.name, {}).setdefault(err.href, nhref)

        class LinkReplacer:
            file_type: str  # set by Container.replace_links()

            def __init__(self, href_map: dict[str, str]) -> None:
                self.href_map = href_map
                self.replaced = False

            def __call__(self, url: str) -> str:
                nhref = self.href_map.get(url)
                if nhref is None:
                    return url
                self.replaced = True
                return nhref

        changed = False
        for name, href_map in replacements.items():
            replacer = LinkReplacer(href_map)
            container.replace_links(name, replacer)
            if replacer.replaced:
                changed = True
        return changed


class BadDestinationType(BaseError):
    level = WARN

    def __init__(self, link_source: str, link_dest: str, link_elem: _Element) -> None:
        BaseError.__init__(self, _('Link points to a file that is not a text document'), link_source, line=link_elem.sourceline)
        self.HELP = _(
            'The link "{0}" points to a file <i>{1}</i> that is not a text (HTML) document.'
            ' Many e-book readers will be unable to follow such a link. You should'
            ' either remove the link or change it to point to a text document.'
            ' For example, if it points to an image, you can create small wrapper'
            ' document that contains the image and change the link to point to that.'
        ).format(link_elem.get('href'), link_dest)
        self.bad_href = link_elem.get('href')


class BadDestinationFragment(BaseError):
    level = WARN

    def __init__(self, link_source: str, link_dest: str, link_elem: _Element, fragment: str) -> None:
        BaseError.__init__(self, _('Link points to a location not present in the target file'), link_source, line=link_elem.sourceline)
        self.bad_href = link_elem.get('href')
        self.HELP = _(
            'The link "{0}" points to a location <i>{1}</i> in the file {2} that does not exist.'
            ' You should either remove the location so that the link points to the top of the file,'
            ' or change the link to point to the correct location.'
        ).format(self.bad_href, fragment, link_dest)


class FileLink(BadLink):
    RULE_NAME = _('Link uses the file:// URL scheme')
    HELP = _(
        'This link uses the file:// URL scheme. This does not work with many e-book readers.'
        ' Remove the file:// prefix and make sure the link points to a file inside the book.'
    )


class LocalLink(BadLink):
    RULE_NAME = _('Link points to a file outside the book')
    HELP = _(
        'This link points to a file outside the book. It will not work if the'
        ' book is read on any computer other than the one it was created on.'
        ' Either fix or remove the link.'
    )


class EmptyLink(BadLink):
    RULE_NAME = _('Empty link')
    HELP = _('This link is empty. This is almost always a mistake. Either fill in the link destination or remove the link tag.')


class UnreferencedResource(BadLink):
    RULE_NAME = _('File is not referenced')
    HELP = _(
        'This file is included in the book but not referred to by any document in the spine.'
        ' This means that the file will not be viewable on most e-book readers. You should '
        ' probably remove this file from the book or add a link to it somewhere.'
    )

    def __init__(self, name: str) -> None:
        BadLink.__init__(self, _('The file %s is not referenced') % name, name)


class UnreferencedDoc(UnreferencedResource):
    RULE_NAME = _('File is not in the spine')
    HELP = _('This file is not in the book spine. All content documents must be in the spine. You should probably add it to the spine.')
    INDIVIDUAL_FIX = _('Append this file to the spine')

    def __call__(self, container: Container) -> bool:
        from calibre.ebooks.oeb.base import OPF

        rmap = {v: k for k, v in container.manifest_id_map.items()}
        if self.name in rmap:
            manifest_id = rmap[self.name]
        else:
            manifest_id = container.add_name_to_manifest(self.name)
        spine = container.opf_xpath('//opf:spine')[0]
        si = spine.makeelement(OPF('itemref'), idref=manifest_id)
        container.insert_into_xml(spine, si)
        container.dirty(container.opf_name)
        return True


class Unmanifested(BadLink):
    RULE_NAME = _('File is not listed in the manifest')
    HELP = _(
        'This file is not listed in the book manifest. While not strictly necessary'
        ' it is good practice to list all files in the manifest. Either list this'
        ' file in the manifest or remove it from the book if it is an unnecessary file.'
    )

    def __init__(self, name: str, unreferenced: bool | None = None) -> None:
        BadLink.__init__(self, _('The file %s is not listed in the manifest') % name, name)
        self.file_action: str | None = None
        if unreferenced is not None:
            self.INDIVIDUAL_FIX = _('Remove %s from the book') % name if unreferenced else _('Add %s to the manifest') % name
            self.file_action = 'remove' if unreferenced else 'add'

    def __call__(self, container: Container) -> bool:
        if self.file_action == 'remove':
            container.remove_item(self.name)
        else:
            rmap = {v: k for k, v in container.manifest_id_map.items()}
            if self.name not in rmap:
                container.add_name_to_manifest(self.name)
        return True


class DanglingFallback(BadLink):
    RULE_NAME = _('Fallback does not exist')
    HELP = _(
        'The fallback attribute of this manifest item refers to an item that does not exist in the manifest.'
        ' Reading systems that need the fallback will not be able to display the item.'
        ' You should either add the fallback item back to the book or remove the fallback attribute.'
    )
    INDIVIDUAL_FIX = _('Remove the fallback attribute')

    def __init__(self, item_name: str, fallback_id: str, opf_name: str, lnum: int | None) -> None:
        BadLink.__init__(self, _('The fallback {0} of {1} does not exist').format(fallback_id, item_name), opf_name, lnum)
        self.fallback_id = fallback_id

    def __call__(self, container: Container) -> bool:
        changed = False
        for item in container.opf_xpath('//opf:manifest/opf:item[@fallback]'):
            if item.get('fallback') == self.fallback_id:
                del item.attrib['fallback']
                changed = True
        if changed:
            container.dirty(container.opf_name)
        return changed


class DanglingLink(BadLink):
    RULE_NAME = _('Linked resource does not exist')

    def __init__(self, text: str, target_name: str, name: str, lnum: int | None, col: int | None) -> None:
        BadLink.__init__(self, text, name, lnum, col)
        self.INDIVIDUAL_FIX = _('Remove all references to %s from the HTML, CSS and SVG files in the book') % target_name
        self.target_name = target_name

    has_batch_fix = True

    def __call__(self, container: Container) -> bool:
        return self.fix_batch(container, (self,))

    @classmethod
    def fix_batch(cls, container: Container, errors: Sequence[DanglingLink]) -> bool:
        targets = frozenset(err.target_name for err in errors)
        return bool(remove_links_to(container, lambda name, *a: name in targets))


class Bookmarks(BadLink):
    RULE_NAME = _('Bookmarks file present')
    HELP = _(
        'This file stores the bookmarks and last opened information from'
        ' the calibre E-book viewer. You can remove it if you do not'
        " need that information, or don't want to share it with"
        ' other people you send this book to.'
    )
    INDIVIDUAL_FIX = _('Remove this file')
    level = INFO

    def __init__(self, name: str) -> None:
        BadLink.__init__(self, _('The bookmarks file used by the calibre E-book viewer is present'), name)

    def __call__(self, container: Container) -> bool:
        container.remove_item(self.name)
        return True


class MimetypeMismatch(BaseError):
    RULE_NAME = _('MIME type does not match file extension')
    level = WARN
    # Only files in the spine are renamed, others just have their MIME type
    # changed in the OPF, but deferring that is harmless
    renames_file = True

    def __init__(self, container: Container, name: str, opf_mt: str, ext_mt: str) -> None:
        self.opf_mt, self.ext_mt = opf_mt, ext_mt
        self.file_name = name
        BaseError.__init__(self, _('The file %s has a MIME type that does not match its extension') % name, container.opf_name)
        ext = name.rpartition('.')[-1]
        self.HELP = _(
            'The file {0} has its MIME type specified as {1} in the OPF file.'
            ' The recommended MIME type for files with the extension "{2}" is {3}.'
            ' You should change either the file extension or the MIME type in the OPF.'
        ).format(name, opf_mt, ext, ext_mt)
        if opf_mt in OEB_DOCS and name in {n for n, l in container.spine_names}:
            self.INDIVIDUAL_FIX = _('Change the file extension to .xhtml')
            self.change_ext_to: str | None = 'xhtml'
        else:
            self.INDIVIDUAL_FIX = _('Change the MIME type for this file in the OPF to %s') % ext_mt
            self.change_ext_to = None

    def __call__(self, container: Container) -> bool:
        # The name of this error is the OPF, so fix_errors() cannot tell if
        # the file was removed or renamed by a previous fix, check here
        if not container.has_name(self.file_name):
            return False
        changed = False
        if self.change_ext_to is not None:
            from calibre.ebooks.oeb.polish.replace import rename_files

            new_name = self.file_name.rpartition('.')[0] + '.' + self.change_ext_to
            c = 0
            while container.has_name(new_name):
                c += 1
                new_name = self.file_name.rpartition('.')[0] + f'{c}.' + self.change_ext_to
            rename_files(container, {self.file_name: new_name})
            changed = True
        else:
            for item in container.opf_xpath(f'//opf:manifest/opf:item[@href and @media-type="{self.opf_mt}"]'):
                name = container.href_to_name(item.get('href'), container.opf_name)
                if name == self.file_name:
                    changed = True
                    item.set('media-type', self.ext_mt)
                    container.mime_map[name] = self.ext_mt
            if changed:
                container.dirty(container.opf_name)
        return changed


def check_mimetypes(container: Container) -> list[BaseError]:
    errors: list[BaseError] = []
    a = errors.append
    for name, mt in container.mime_map.items():
        gt = container.guess_type(name)
        if mt != gt:
            if mt == 'application/oebps-page-map+xml' and name.lower().endswith('.xml'):
                continue
            a(MimetypeMismatch(container, name, mt, gt))
    return errors


def check_link_destination(container: Container, dest_map: dict[str, set[str]], name: str, href: str, a: _Element, errors: list[BaseError]) -> None:
    if href.startswith('#'):
        tname = name
    else:
        try:
            tname = container.href_to_name(href, name)
        except ValueError:
            tname = None  # Absolute links to files on another drive in windows cause this
    if tname and tname in container.mime_map:
        if container.mime_map[tname] not in OEB_DOCS:
            errors.append(BadDestinationType(name, tname, a))
        else:
            root = container.parsed(tname)
            if isinstance(root, etree._Element):
                if tname not in dest_map:
                    # Only anchor elements are link destinations via their name attribute
                    dest_map[tname] = set(root.xpath('//*/@id|//*[local-name()="a"]/@name'))
                purl = urlparse(href)
                frag = purl.fragment
                # Browsers try the fragment as is and then percent-decoded
                if frag and frag not in dest_map[tname] and urlunquote(frag) not in dest_map[tname]:
                    errors.append(BadDestinationFragment(name, tname, a, purl.fragment))
            else:
                errors.append(BadDestinationType(name, tname, a))


def check_link_destinations(container: Container) -> list[BaseError]:
    "Check destinations of links that point to HTML files"
    errors: list[BaseError] = []
    dest_map: dict[str, set[str]] = {}
    opf_type = guess_type('a.opf')
    ncx_type = guess_type('a.ncx')
    for name, mt in container.mime_map.items():
        if mt in OEB_DOCS:
            root = container.parsed(name)
            assert isinstance(root, etree._Element)
            for a in root.xpath('//*[local-name()="a" and @href]'):
                href = a.get('href')
                check_link_destination(container, dest_map, name, href, a, errors)
        elif mt == opf_type:
            for a in container.opf_xpath('//opf:reference[@href]'):
                if container.book_type == 'azw3' and a.get('type') in {
                    'cover',
                    'other.ms-coverimage-standard',
                    'other.ms-coverimage',
                }:
                    continue
                href = cast('str', a.get('href'))  # selected by the XPath expression
                check_link_destination(container, dest_map, name, href, a, errors)
        elif mt == ncx_type:
            root = container.parsed(name)
            assert isinstance(root, etree._Element)
            for a in root.xpath('//*[local-name() = "content" and @src]'):
                href = a.get('src')
                check_link_destination(container, dest_map, name, href, a, errors)

    return errors


def find_referenced_names_in_smil(container: Container, name: str) -> Iterator[str | None]:
    root = container.parsed(name)
    assert isinstance(root, etree._Element)
    for src in root.xpath('//*[local-name()="audio" and @src]/@src'):
        yield container.href_to_name(src, name)


def canonical_name(container: Container, name: str) -> str:
    """Return the name of the file in the book that name refers to, correcting
    for case mismatches. Case mismatches are reported as CaseMismatch errors
    by check_links(), so they must not also cause the file they point to, to be
    treated as missing or unreferenced, as the fixes for those errors would
    conflict with the CaseMismatch fix, for example by deleting the file."""
    return case_mismatched_name(container, name) or name


def locate_spine_media_overlays(container: Container) -> Iterator[str]:
    mmap = {item.get('id', ''): item for item in container.manifest_items}
    # Don't use container.spine_iter as it ignores items whose href has a case mismatch
    for idref in container.opf_xpath('//opf:spine/opf:itemref/@idref'):
        if (m := mmap.get(idref)) is not None and (mo_id := m.get('media-overlay')) and (mo := mmap.get(mo_id)) is not None and (href := mo.get('href')):
            if (name := container.href_to_name(href, container.opf_name)) and (name := canonical_name(container, name)) in container.mime_map:
                match mo.get('media-type'):
                    case 'application/smil+xml':
                        for x in find_referenced_names_in_smil(container, name):
                            if x:
                                yield canonical_name(container, x)


def check_links(container: Container) -> list[BaseError]:
    links_map: defaultdict[str, set[str]] = defaultdict(set)
    xml_types = {guess_type('a.opf'), guess_type('a.ncx'), SVG_MIME}
    errors: list[BaseError] = []
    a = errors.append
    folder_case_map: FolderCaseMap = {}

    def fl(x: str) -> str:
        x = repr(x)
        x = x.removeprefix('u')
        return x

    for name, mt in container.mime_map.items():
        if mt in OEB_DOCS or mt in OEB_STYLES or mt in xml_types:
            for href, lnum, col in container.iterlinks(name):
                # Container.iterlinks() only yields values of attributes that are present
                href = cast('str', href)
                if not href:
                    a(EmptyLink(_('The link is empty'), name, lnum, col))
                try:
                    tname = container.href_to_name(href, name)
                except ValueError:
                    tname = None  # Absolute paths to files on another drive in windows cause this
                if tname is not None:
                    cname: str | None = None
                    if container.exists(tname):
                        if tname in container.mime_map:
                            links_map[name].add(tname)
                        elif os.path.isdir(container.name_to_abspath(tname)):
                            a(FolderLink(_('The linked resource %s is a folder') % fl(href), name, lnum, col))
                        else:
                            # Filesystem says the file exists, but it is not in
                            # the mime_map, so there is a case mismatch
                            cname = actual_case_for_name(container, tname, folder_case_map)
                    elif (cname := corrected_case_for_name(container, tname, folder_case_map)) is None:
                        a(DanglingLink(_('The linked resource %s does not exist') % fl(href), tname, name, lnum, col))
                    if cname is not None:
                        if cname in container.mime_map:
                            # The link still references the file, so it is not unreferenced
                            links_map[name].add(cname)
                        a(CaseMismatch(href, cname, name, lnum, col))
                else:
                    try:
                        purl = urlparse(href)
                    except ValueError:
                        a(MalformedURL(_('The URL {} could not be parsed').format(href), name, lnum, col))
                    else:
                        if purl.scheme == 'file':
                            a(FileLink(_('The link %s is a file:// URL') % fl(href), name, lnum, col))
                        elif purl.path and purl.path.startswith('/') and purl.scheme in {'', 'file'}:
                            a(LocalLink(_('The link %s points to a file outside the book') % fl(href), name, lnum, col))
                        elif purl.path and purl.scheme in {'', 'file'} and ':' in urlunquote(purl.path):
                            a(
                                InvalidCharInLink(
                                    _('The link %s contains a : character, this will cause errors on Windows computers') % fl(href),
                                    name,
                                    lnum,
                                    col,
                                )
                            )

    def canonical(x: str) -> str:
        return canonical_name(container, x)

    manifest_id_map = container.manifest_id_map
    spine_docs: set[str] = set()
    for idref in container.opf_xpath('//opf:spine/opf:itemref/@idref'):
        if (sname := manifest_id_map.get(idref)) and (sname := canonical(sname)) in container.mime_map:
            spine_docs.add(sname)
    spine_styles = {tname for name in spine_docs for tname in links_map[name] if container.mime_map.get(tname, None) in OEB_STYLES}
    num = -1
    while len(spine_styles) > num:
        # Handle import rules in stylesheets
        num = len(spine_styles)
        spine_styles |= {tname for name in spine_styles for tname in links_map[name] if container.mime_map.get(tname, None) in OEB_STYLES}
    seen = set(OEB_DOCS) | set(OEB_STYLES)
    spine_resources = {tname for name in spine_docs | spine_styles for tname in links_map[name] if container.mime_map[tname] not in seen}
    # Resources referenced by SVG images, such as images in <image> elements,
    # are used if the SVG image is used
    pending = [name for name in spine_resources if container.mime_map[name] == SVG_MIME]
    while pending:
        for tname in links_map[pending.pop()]:
            if tname not in spine_resources and container.mime_map[tname] not in seen:
                spine_resources.add(tname)
                if container.mime_map[tname] == SVG_MIME:
                    pending.append(tname)
    # Resources that are manifest fallbacks of used items are used as well
    fallback_map: dict[str, str] = {}
    for item in container.opf_xpath('//opf:manifest/opf:item[@href and @fallback]'):
        if (iname := container.href_to_name(item.get('href'), container.opf_name)) is None:
            continue
        iname = canonical(iname)
        fid = item.get('fallback') or ''
        if (fname := manifest_id_map.get(fid)) is None:
            a(DanglingFallback(iname, fid, container.opf_name, item.sourceline))
        else:
            fallback_map[iname] = canonical(fname)
    pending = list(spine_docs | spine_resources)
    while pending:
        fname = fallback_map.get(pending.pop())
        if fname is not None and fname in container.mime_map and fname not in spine_resources and fname not in spine_docs:
            if container.mime_map[fname] in OEB_DOCS:
                spine_docs.add(fname)
            else:
                spine_resources.add(fname)
            pending.append(fname)
    media_overlays = frozenset(locate_spine_media_overlays(container))
    unreferenced = set()

    cover_name = container.guide_type_map.get('cover', None)
    if cover_name is not None:
        cover_name = canonical(cover_name)
    nav_items = frozenset(canonical(x) for x in container.manifest_items_with_property('nav') if x)
    raster_cover_names = set()
    if (rcn := get_raster_cover_name(container)) is not None:
        raster_cover_names.add(canonical(rcn))
    # get_raster_cover_name() ignores <meta name="cover"> if the case of the
    # href of the item it points to does not match the actual file
    for item_id in container.opf_xpath('//opf:meta[@name="cover"]/@content'):
        if (rcn := manifest_id_map.get(item_id)) is not None:
            raster_cover_names.add(canonical(rcn))

    for name, mt in container.mime_map.items():
        if mt in OEB_STYLES and name not in spine_styles:
            a(UnreferencedResource(name))
        elif mt in OEB_DOCS and name not in spine_docs and name not in nav_items:
            a(UnreferencedDoc(name))
        elif (
            (mt in OEB_FONTS or mt.partition('/')[0] in {'image', 'audio', 'video'})
            and name not in spine_resources
            and name != cover_name
            and name not in media_overlays
        ):
            if mt.partition('/')[0] == 'image' and name in raster_cover_names:
                continue
            a(UnreferencedResource(name))
        else:
            continue
        unreferenced.add(name)

    manifest_names = {canonical(x) for x in manifest_id_map.values() if x}
    for name in container.mime_map:
        if name not in manifest_names and not container.ok_to_be_unmanifested(name):
            a(Unmanifested(name, unreferenced=name in unreferenced))
        if name == 'META-INF/calibre_bookmarks.txt':
            a(Bookmarks(name))

    return errors


def get_html_ids(raw_data: bytes) -> set[str]:
    ans: set[str] = set()
    root = parse_html5(raw_data, discard_namespaces=True, line_numbers=False, fix_newlines=False)
    for body in root.xpath('//body'):
        ans.update(set(body.xpath('descendant-or-self::*/@id')))
        ans.update(set(body.xpath('descendant::a/@name')))
    return ans


def check_external_links(
    container: Container, progress_callback: Callable[[int, int], object] = (lambda num, total: None), check_anchors: bool = True
) -> list[tuple[list[ExternalLinkLocation], Exception, str]]:
    progress_callback(0, 0)
    external_links: defaultdict[str, list[ExternalLinkLocation]] = defaultdict(list)
    for name, mt in container.mime_map.items():
        if mt in OEB_DOCS or mt in OEB_STYLES or mt == SVG_MIME:
            for href, lnum, col in container.iterlinks(name):
                # Container.iterlinks() only yields values of attributes that are present
                href = cast('str', href)
                purl = urlparse(href)
                if purl.scheme in ('http', 'https'):
                    external_links[href].append((name, href, lnum, col))
    if not external_links:
        return []
    items: Queue[tuple[str, list[ExternalLinkLocation]]] = Queue()
    ans: list[tuple[list[ExternalLinkLocation], Exception, str]] = []
    for el in external_links.items():
        items.put(el)
    progress_callback(0, len(external_links))
    done: list[None] = []
    downloaded_html_ids: dict[str, AbstractSet[str]] = {}

    def check_links() -> None:
        br = browser(honor_time=False, verify_ssl_certificates=False)
        while True:
            try:
                full_href, locations = items.get_nowait()
            except Empty:
                return
            href, frag = full_href.partition('#')[::2]
            try:
                res = br.open(href, timeout=10)
            except Exception as e:
                ans.append((locations, e, full_href))
            else:
                if frag and check_anchors:
                    ct = res.info().get('Content-Type')
                    if ct and ct.split(';')[0].lower() in {'text/html', XHTML_MIME}:
                        ids = downloaded_html_ids.get(href)
                        if ids is None:
                            try:
                                ids = downloaded_html_ids[href] = get_html_ids(res.read())
                            except Exception:
                                ids = downloaded_html_ids[href] = frozenset()
                        if frag not in ids:
                            ans.append((locations, ValueError(f'HTML anchor {frag} not found on the page'), full_href))
                res.close()
            finally:
                done.append(None)
                progress_callback(len(done), len(external_links))

    workers = [Thread(name='CheckLinks', target=check_links) for i in range(min(10, len(external_links)))]
    for w in workers:
        w.daemon = True
        w.start()

    for w in workers:
        w.join()
    return ans
