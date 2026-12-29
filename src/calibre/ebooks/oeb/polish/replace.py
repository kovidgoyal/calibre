#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import codecs
import os
import posixpath
import shutil
from collections import Counter, defaultdict
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlparse, urlunparse

from kgcss import RuleType, remove_url_values
from lxml import etree

from calibre import sanitize_file_name
from calibre.ebooks.chardet import strip_encoding_declarations
from calibre.ebooks.oeb.polish.utils import extract
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from kgcss import DeclarationBlock, Stylesheet

    from calibre.ebooks.oeb.polish.container import Container

#: Maps (name, fragment) to a new fragment
type FragMap = Callable[[str, str], str | None]
#: Called with (name, href, fragment), return True to remove the link
type LinkPredicate = Callable[[str | None, str, str | None], bool]


class LinkReplacer:
    file_type: str

    def __init__(self, base: str, container: Container, link_map: Mapping[str, str], frag_map: FragMap) -> None:
        self.base = base
        self.frag_map = frag_map
        self.link_map = link_map
        self.container = container
        self.replaced = False

    def __call__(self, url: str) -> str:
        if url and url.startswith('#'):
            repl = self.frag_map(self.base, url[1:])
            if not repl or repl == url[1:]:
                return url
            self.replaced = True
            return '#' + repl
        name = self.container.href_to_name(url, self.base)
        if not name:
            return url
        nname = self.link_map.get(name, None)
        if not nname:
            return url
        purl = urlparse(url)
        href = self.container.name_to_href(nname, self.base)
        if purl.fragment:
            nfrag = self.frag_map(name, purl.fragment)
            if nfrag:
                href += f'#{nfrag}'
        if href != url:
            self.replaced = True
        return href


class IdReplacer:
    file_type: str

    def __init__(self, base: str, container: Container, id_map: Mapping[str, Mapping[str, str]]) -> None:
        self.base, self.container, self.replaced = base, container, False
        self.id_map = id_map

    def __call__(self, url: str) -> str:
        if url and url.startswith('#'):
            imap = self.id_map.get(self.base, {})
            repl = imap.get(url[1:])
            # Values of idref attributes are not URL encoded
            if repl is None and self.file_type != 'idref':
                repl = imap.get(unquote(url[1:]))
            if repl is None or repl == url[1:]:
                return url
            self.replaced = True
            return '#' + repl
        name = self.container.href_to_name(url, self.base)
        if not name:
            return url
        id_map = self.id_map.get(name)
        if id_map is None:
            return url
        purl = urlparse(url)
        # As in check_link_destination(), try the literal id before decoding
        nfrag = id_map.get(purl.fragment, id_map.get(unquote(purl.fragment)))
        if nfrag is None:
            return url
        purl = purl._replace(fragment=nfrag)
        href = urlunparse(purl)
        if href != url:
            self.replaced = True
        return href


class LinkRebaser:
    file_type: str

    def __init__(self, container: Container, old_name: str, new_name: str, *, rename_self: bool = True) -> None:
        self.old_name, self.new_name = old_name, new_name
        self.container = container
        self.rename_self = rename_self
        self.replaced = False

    def __call__(self, url: str) -> str:
        if url and url.startswith('#'):
            return url
        purl = urlparse(url)
        frag = purl.fragment
        name = self.container.href_to_name(url, self.old_name)
        if not name:
            return url
        if self.rename_self and name == self.old_name:
            name = self.new_name
        href = self.container.name_to_href(name, self.new_name)
        if frag:
            href += '#' + frag
        if href != url:
            self.replaced = True
        return href


def replace_links(container: Container, link_map: Mapping[str, str], frag_map: FragMap = lambda name, frag: frag, replace_in_opf: bool = False) -> None:
    """
    Replace links to files in the container. Will iterate over all files in the container and change the specified links in them.

    :param link_map: A mapping of old canonical name to new canonical name. For example: :code:`{'images/old.png': 'images/new.png'}`
    :param frag_map: A callable that takes two arguments ``(name, anchor)`` and
        returns a new anchor. This is useful if you need to change the anchors in
        HTML files. By default, it does nothing. For links that are only a fragment,
        such as ``#anchor``, it is called with the name of the file containing the link.
        For links that include a file name, it is called with the canonical name of
        the target file, but only if that name is in ``link_map``. To change such anchors
        without renaming the target file, map its name to itself, for example:
        :code:`{'text/chapter.html': 'text/chapter.html'}`. To change anchors without
        renaming any files, :func:`replace_ids` is simpler.
    :param replace_in_opf: If False, links are not replaced in the OPF file.

    """
    for name, media_type in container.mime_map.items():
        if name == container.opf_name and not replace_in_opf:
            continue
        repl = LinkReplacer(name, container, link_map, frag_map)
        container.replace_links(name, repl)


def replace_ids(container: Container, id_map: Mapping[str, Mapping[str, str]]) -> bool:
    """
    Replace all links in the container that pointed to the changed ids.

    :param id_map: A mapping of {name:id_map} where each id_map is a mapping of {old_id:new_id}
    :return: True iff at least one link was changed

    """
    changed = False
    for name, media_type in container.mime_map.items():
        repl = IdReplacer(name, container, id_map)
        container.replace_links(name, repl)
        if name == container.opf_name:
            imap = id_map.get(name, {})
            for item in container.opf_xpath('//*[@idref]'):
                old_id = item.get('idref')
                if old_id is not None:
                    new_id = imap.get(old_id)
                    if new_id is not None:
                        item.set('idref', new_id)
        if repl.replaced:
            changed = True
    return changed


def smarten_punctuation(container: Container, report: Callable[[str], object]) -> bool:
    from calibre.ebooks.conversion.preprocess import smarten_punctuation

    smartened = False
    for path in container.spine_items:
        name = container.abspath_to_name(path)
        changed = False
        with container.open(name, 'r+b') as f:
            html = container.decode(f.read())
            newhtml = smarten_punctuation(html, container.log)
            if newhtml != html:
                changed = True
                report(_('Smartened punctuation in: %s') % name)
                newhtml = strip_encoding_declarations(newhtml)
                f.seek(0)
                f.truncate()
                f.write(codecs.BOM_UTF8 + newhtml.encode('utf-8'))
        if changed:
            # Add an encoding declaration (it will be added automatically when
            # serialized)
            root = container.parsed(name)
            assert isinstance(root, etree._Element)  # spine items are HTML
            for m in root.xpath('descendant::*[local-name()="meta" and @http-equiv]'):
                m.getparent().remove(m)
            container.dirty(name)
            smartened = True
    if not smartened:
        report(_('No punctuation that could be smartened found'))
    return smartened


def rename_files(container: Container, file_map: Mapping[str, str]) -> None:
    """
    Rename files in the container, automatically updating all links to them.

    :param file_map: A mapping of old canonical name to new canonical name, for
        example: :code:`{'text/chapter1.html': 'chapter1.html'}`.
    """
    overlap = set(file_map).intersection(set(file_map.values()))
    if overlap:
        raise ValueError('Circular rename detected. The files {} are both rename targets and destinations'.format(', '.join(overlap)))
    for name, dest in file_map.items():
        if container.exists(dest):
            if name != dest and name.lower() == dest.lower():
                # A case change on an OS with a case insensitive file-system.
                continue
            raise ValueError(f'Cannot rename {name} to {dest} as {dest} already exists')
    if len(tuple(file_map.values())) != len(set(file_map.values())):
        raise ValueError('Cannot rename, the set of destination files contains duplicates')
    link_map: dict[str, str] = {}
    for current_name, new_name in file_map.items():
        container.rename(current_name, new_name)
        if new_name != container.opf_name:  # OPF is handled by the container
            link_map[current_name] = new_name
    replace_links(container, link_map, replace_in_opf=True)


def replace_file(container: Container, name: str, path: str, basename: str, force_mt: str | None = None) -> None:
    dirname, base = name.rpartition('/')[0::2]
    nname = sanitize_file_name(basename)
    if dirname:
        nname = dirname + '/' + nname
    with open(path, 'rb') as src:
        if name != nname:
            count = 0
            b, e = nname.rpartition('.')[0::2]
            while container.exists(nname):
                count += 1
                nname = b + f'_{count}.{e}'
            rename_files(container, {name: nname})
            mt = force_mt or container.guess_type(nname)
            container.mime_map[nname] = mt
            for itemid, q in container.manifest_id_map.items():
                if q == nname:
                    for item in container.opf_xpath(f'//opf:manifest/opf:item[@href and @id="{itemid}"]'):
                        item.set('media-type', mt)
        container.dirty(container.opf_name)
        with container.open(nname, 'wb') as dest:
            shutil.copyfileobj(src, dest)


def mt_to_category(container: Container, mt: str) -> str:
    from calibre.ebooks.oeb.base import OEB_DOCS, OEB_STYLES
    from calibre.ebooks.oeb.polish.utils import OEB_FONTS, guess_type

    if mt in OEB_DOCS:
        category = 'text'
    elif mt in OEB_STYLES:
        category = 'style'
    elif mt in OEB_FONTS:
        category = 'font'
    elif mt == guess_type('a.opf'):
        category = 'opf'
    elif mt == guess_type('a.ncx'):
        category = 'toc'
    else:
        category = mt.partition('/')[0]
    return category


def get_recommended_folders(container: Container, names: Iterable[str]) -> dict[str, str]:
    """Return the folders that are recommended for the given filenames. The
    recommendation is based on where the majority of files of the same type are
    located in the container. If no files of a particular type are present, the
    recommended folder is assumed to be the folder containing the OPF file."""
    from calibre.ebooks.oeb.polish.utils import guess_type

    counts: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for name, mt in container.mime_map.items():
        folder = name.rpartition('/')[0] if '/' in name else ''
        counts[mt_to_category(container, mt)][folder] += 1

    try:
        opf_folder = counts['opf'].most_common(1)[0][0]
    except KeyError:
        opf_folder = ''

    recommendations = {category: counter.most_common(1)[0][0] for category, counter in counts.items()}
    return {n: recommendations.get(mt_to_category(container, guess_type(os.path.basename(n))), opf_folder) for n in names}


def normalize_case(container: Container, val: str) -> str:

    def safe_listdir(x: str) -> list[str] | tuple[()]:
        try:
            return os.listdir(x)
        except OSError:
            return ()

    parts = val.split('/')
    ans: list[str] = []
    for i in range(len(parts)):
        q = '/'.join(parts[: i + 1])
        x = container.name_to_abspath(q)
        xl = parts[i].lower()
        candidates = [c for c in safe_listdir(os.path.dirname(x)) if c != parts[i] and c.lower() == xl]
        ans.append(candidates[0] if candidates else parts[i])
    return '/'.join(ans)


def rationalize_folders(container: Container, folder_type_map: dict[str, str]) -> dict[str, str]:
    all_names = set(container.mime_map)
    new_names: set[str] = set()
    name_map: dict[str, str] = {}
    for key in tuple(folder_type_map):
        val = folder_type_map[key]
        folder_type_map[key] = normalize_case(container, val)
    for name in all_names:
        if name.startswith('META-INF/'):
            continue
        category = mt_to_category(container, container.mime_map[name])
        folder = folder_type_map.get(category)
        if folder is not None:
            bn = posixpath.basename(name)
            new_name = posixpath.join(folder, bn)
            if new_name != name:
                c = 0
                while new_name in all_names or new_name in new_names:
                    c += 1
                    n, ext = bn.rpartition('.')[0::2]
                    new_name = posixpath.join(folder, f'{n}_{c}.{ext}')
                name_map[name] = new_name
                new_names.add(new_name)
    return name_map


def remove_links_in_sheet(href_to_name: Callable[[str], str | None], sheet: Stylesheet, predicate: LinkPredicate) -> bool:
    changed = False
    for r in tuple(sheet.rules.of_type(RuleType.IMPORT)):
        if predicate(href_to_name(r.href), r.href, None):
            sheet.delete_rule(r)
            changed = True

    for dec in sheet.iter_declaration_blocks():
        changed = remove_links_in_declaration(href_to_name, dec, predicate) or changed
    return changed


def remove_links_in_declaration(href_to_name: Callable[[str], str | None], style: DeclarationBlock, predicate: LinkPredicate) -> bool:
    return remove_url_values(style, lambda url: predicate(href_to_name(url), url, None))


def remove_links_to(container: Container, predicate: LinkPredicate) -> set[str]:
    """predicate must be a function that takes the arguments (name, href,
    fragment=None) and returns True iff the link should be removed"""
    from calibre.ebooks.oeb.base import OEB_DOCS, OEB_STYLES, SVG, SVG_MIME, XHTML, XPath, iterlinks, rewrite_srcset

    stylepath = XPath('//h:style|//svg:style')
    styleattrpath = XPath('//*[@style]')
    # Elements that are useless without their link and so are removed entirely
    link_only_tags = frozenset((XHTML('link'), XHTML('img'), SVG('image')))
    changed: set[str] = set()
    for name, mt in container.mime_map.items():
        removed = False
        root: etree._Element | None = None
        if mt in OEB_DOCS:
            parsed = container.parsed(name)
            assert isinstance(parsed, etree._Element)
            root = parsed
        elif mt == SVG_MIME:
            root = container.parsed_svg(name)
        if root is not None:
            srcset_elems: list[etree._Element] = []
            for el, attr, href, pos in iterlinks(root, find_links_in_css=False):
                if attr == 'srcset':
                    # Only the matching candidates are removed, below
                    if not srcset_elems or srcset_elems[-1] is not el:
                        srcset_elems.append(el)
                    continue
                hname = container.href_to_name(href, name)
                frag = href.partition('#')[-1]
                if predicate(hname, href, frag):
                    if attr is None:
                        el.text = None
                    elif el.tag in link_only_tags:
                        extract(el)
                    else:
                        del el.attrib[attr]
                    removed = True

            def srcset_repl(href: str, base: str = name) -> str | None:
                return None if predicate(container.href_to_name(href, base), href, href.partition('#')[-1]) else href

            for el in srcset_elems:
                srcset = el.get('srcset')
                if srcset:
                    new_srcset = rewrite_srcset(srcset, srcset_repl)
                    if new_srcset is None:
                        del el.attrib['srcset']
                        removed = True
                    elif new_srcset != srcset:
                        el.set('srcset', new_srcset)
                        removed = True
            for tag in stylepath(root):
                if tag.text and (tag.get('type') or 'text/css').lower() == 'text/css':
                    sheet = container.parse_stylesheet(tag.text)
                    if remove_links_in_sheet(partial(container.href_to_name, base=name), sheet, predicate):
                        tag.text = container.stylesheet_text(sheet)
                        removed = True
            for tag in styleattrpath(root):
                style = tag.get('style')
                if style:
                    block = container.parse_style(style)
                    if remove_links_in_declaration(partial(container.href_to_name, base=name), block, predicate):
                        removed = True
                        tag.set('style', block.to_css(single_line=True))
        elif mt in OEB_STYLES:
            sheet = container.parsed_stylesheet(name)
            removed = remove_links_in_sheet(partial(container.href_to_name, base=name), sheet, predicate)
        if removed:
            changed.add(name)
    for i in changed:
        container.dirty(i)
    return changed


def get_spine_order_for_all_files(container: Container) -> dict[str | None, tuple[int, int]]:
    linear_names: list[str] = []
    non_linear_names: list[str] = []
    for name, is_linear in container.spine_names:
        (linear_names if is_linear else non_linear_names).append(name)
    all_names = linear_names + non_linear_names
    spine_names = frozenset(all_names)
    ans: dict[str | None, tuple[int, int]] = {}
    for spine_pos, name in enumerate(all_names):
        ans.setdefault(name, (spine_pos, -1))
        for i, href in enumerate(container.iterlinks(name, get_line_numbers=False)):
            lname = container.href_to_name(href, name)
            if lname not in spine_names:
                ans.setdefault(lname, (spine_pos, i))
    return ans
