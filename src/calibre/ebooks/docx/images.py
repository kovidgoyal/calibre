#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import os
import re
from collections import defaultdict
from copy import deepcopy
from typing import TYPE_CHECKING, cast

from lxml.html.builder import HR, IMG

from calibre import sanitize_file_name
from calibre.constants import iswindows
from calibre.ebooks.docx.names import SVG_BLIP_URI, barename
from calibre.ptempfile import base_dir as tempfile_base_dir
from calibre.utils.filenames import ascii_filename
from calibre.utils.img import image_to_data, resize_to_fit
from calibre.utils.imghdr import what

if TYPE_CHECKING:
    import unittest
    from collections.abc import Iterator

    from lxml.etree import _Element
    from lxml.html import HtmlElement

    from calibre.ebooks.docx.container import DOCX
    from calibre.ebooks.docx.names import AttrGetter, DOCXNamespace, XPathFunc
    from calibre.ebooks.docx.styles import PageProperties
    from calibre.utils.logging import Log


LINKED_IMAGE_TYPES = frozenset(('jpeg', 'png', 'gif', 'webp', 'bmp', 'tiff', 'emf'))


class LinkedImageNotFound(ValueError):
    def __init__(self, fname: str, reason: str = 'not found') -> None:
        ValueError.__init__(self, fname)
        self.fname = fname
        self.reason = reason


def image_filename(x: str) -> str:
    return sanitize_file_name(re.sub(r'[^0-9a-zA-Z.-]', '_', ascii_filename(x)).lstrip('_').lstrip('.'))


def emu_to_pt(x: float) -> float:
    return x / 12700


def pt_to_emu(x: float) -> int:
    return int(x * 12700)


def get_image_properties(parent: _Element, XPath: XPathFunc, get: AttrGetter) -> tuple[dict[str, str], str | None, str | None]:
    width = height = None
    for extent in XPath('./wp:extent')(parent):
        try:
            width = emu_to_pt(int(extent.get('cx')))
        except TypeError, ValueError:
            pass
        try:
            height = emu_to_pt(int(extent.get('cy')))
        except TypeError, ValueError:
            pass
    ans: dict[str, str] = {}
    if width is not None:
        ans['width'] = f'{width:.3g}pt'
    if height is not None:
        ans['height'] = f'{height:.3g}pt'

    alt = None
    title = None
    for docPr in XPath('./wp:docPr')(parent):
        alt = docPr.get('descr') or alt
        title = docPr.get('title') or title
        if docPr.get('hidden', None) in {'true', 'on', '1'}:
            ans['display'] = 'none'
    transforms = []
    for graphic in XPath('./a:graphic')(parent):
        for xfrm in XPath('descendant::a:xfrm')(graphic):
            rot = xfrm.get('rot')
            if rot:
                try:
                    rot = int(rot) / 60000
                except Exception:
                    rot = None
            if rot:
                transforms.append(f'rotate({rot:g}deg)')
            fliph = xfrm.get('flipH')
            if fliph in ('1', 'true'):
                transforms.append('scaleX(-1)')
            flipv = xfrm.get('flipV')
            if flipv in ('1', 'true'):
                transforms.append('scaleY(-1)')

    if transforms:
        ans['transform'] = ' '.join(transforms)

    return ans, alt, title


def get_image_margins(elem: _Element) -> dict[str, str]:
    ans: dict[str, str] = {}
    for w, css in {'L': 'left', 'T': 'top', 'R': 'right', 'B': 'bottom'}.items():
        val = elem.get(f'dist{w}', None)
        if val is not None:
            try:
                pt = emu_to_pt(int(val))
            except ValueError:
                continue
            ans[f'padding-{css}'] = f'{pt:.3g}pt'
    return ans


def get_hpos(anchor: _Element, page_width: float, XPath: XPathFunc, get: AttrGetter, width_frac: float) -> float:
    for ph in XPath('./wp:positionH')(anchor):
        rp = ph.get('relativeFrom', None)
        if rp == 'leftMargin':
            return 0 + width_frac
        if rp == 'rightMargin':
            return 1 + width_frac
        al = None
        almap = {'left': 0, 'center': 0.5, 'right': 1}
        for align in XPath('./wp:align')(ph):
            al = almap.get(align.text)
            if al is not None:
                if rp == 'page':
                    return al
                return al + width_frac
        for po in XPath('./wp:posOffset')(ph):
            try:
                pos = emu_to_pt(int(po.text))
            except TypeError, ValueError:
                continue
            return pos / page_width + width_frac

    for sp in XPath('./wp:simplePos')(anchor):
        try:
            x = emu_to_pt(int(sp.get('x', None)))
        except TypeError, ValueError:
            continue
        return x / page_width + width_frac

    return 0


def is_positioned_at_paragraph_start(anchor: _Element, namespace: DOCXNamespace) -> bool:
    XPath = namespace.XPath
    if anchor.get('simplePos') in {'1', 'true'} or not XPath('./wp:wrapSquare|./wp:wrapTight|./wp:wrapThrough|./wp:wrapTopAndBottom')(anchor):
        return False
    for offset in XPath('./wp:positionV[@relativeFrom="paragraph"]/wp:posOffset')(anchor):
        try:
            # Word wraps the first line of the paragraph around the image only
            # if the top of the image is less than about a line below it
            return emu_to_pt(int(offset.text)) <= 12
        except TypeError, ValueError:
            pass
    return False


def move_floats_to_paragraph_start(doc: _Element, namespace: DOCXNamespace) -> None:
    """
    Word positions floating images independently of the location of their
    anchor in the text. HTML cannot do that, so move the images that Word
    places at the top of their paragraph to the start of the paragraph.
    """
    XPath = namespace.XPath
    moves: defaultdict[_Element, list[tuple[_Element, _Element]]] = defaultdict(list)
    # Only runs that are children of the paragraph, so that images inside
    # hyperlinks stay linked
    for drawing in XPath('//w:p/w:r/w:drawing')(doc):
        if not any(is_positioned_at_paragraph_start(anchor, namespace) for anchor in XPath('./wp:anchor')(drawing)):
            continue
        run = drawing.getparent()
        assert run is not None  # guaranteed by the XPath
        # Do not move images to before a page break or out of a field
        page_break = 'w:br[@w:type="page" or @w:type="column"]'
        if XPath(f'preceding-sibling::{page_break}')(drawing) or XPath(f'preceding-sibling::w:r/{page_break}|preceding-sibling::w:hyperlink/w:r/{page_break}')(
            run
        ):
            continue
        field_chars = [namespace.get(x, 'w:fldCharType') for x in XPath('preceding-sibling::w:r/w:fldChar')(run)]
        if field_chars.count('begin') > field_chars.count('end'):
            continue
        p = run.getparent()
        assert p is not None  # guaranteed by the XPath
        moves[p].append((run, drawing))

    for p, drawings in moves.items():
        first = XPath('./w:r|./w:hyperlink')(p)[0]
        idx = p.index(first)
        for run, drawing in drawings:
            new_run = p.makeelement(namespace.expand('w:r'))
            for rpr in XPath('./w:rPr')(run):
                new_run.append(deepcopy(rpr))
            new_run.append(drawing)
            p.insert(idx, new_run)
            idx += 1


class Images:
    def __init__(self, namespace: DOCXNamespace, log: Log) -> None:
        self.namespace = namespace
        self.rid_map: dict[str, str] = {}
        self.used: dict[tuple[str, int | None, int | None], str] = {}
        self.resized = {}
        self.names: set[str] = set()
        self.all_images: set[str] = set()
        self.links: list[tuple[HtmlElement, dict[str, str], dict[str, str]]] = []
        self.log = log

    def __call__(self, relationships_by_id: dict[str, str]) -> None:
        self.rid_map = relationships_by_id

    def linked_image_path(self, src: str) -> str | None:
        # Linked images are read from the filesystem of the machine doing
        # the conversion, so only allow files that are in the folder
        # containing the DOCX file (or its sub-folders), to prevent a
        # malicious document from exfiltrating arbitrary files.
        docx_path = getattr(self.docx, 'name', None)
        if not docx_path or not os.path.isfile(docx_path):
            return None
        base_dir = os.path.dirname(os.path.abspath(docx_path))
        if os.path.normcase(os.path.realpath(base_dir)) == os.path.normcase(os.path.realpath(tempfile_base_dir())):
            # The GUI converts a copy of the book placed directly in calibre's
            # shared temporary folder, which contains unrelated files
            return None

        def is_inside(path: str, root: str) -> bool:
            path, root = os.path.normcase(path), os.path.normcase(root)
            try:
                return os.path.commonpath((path, root)) == root
            except ValueError:  # different drives on windows
                return False

        # Check the lexical path first, so that the filesystem is not touched
        # at all for paths outside the allowed folder (e.g. UNC paths)
        path = os.path.abspath(os.path.join(base_dir, src))
        if not is_inside(path, base_dir):
            return None
        real_path, real_base = os.path.realpath(path), os.path.realpath(base_dir)
        if not is_inside(real_path, real_base) or not os.path.isfile(real_path):
            return None
        return real_path

    def read_image_data(self, fname: str, base: str | None = None) -> tuple[bytes, str]:
        if fname.startswith('file://'):
            src = fname[len('file://') :]
            if iswindows and src and src[0] == '/':
                src = src[1:]
            path = self.linked_image_path(src) if src else None
            if path is None:
                raise LinkedImageNotFound(src)
            with open(path, 'rb') as rawsrc:
                raw = rawsrc.read()
            if what(None, raw) not in LINKED_IMAGE_TYPES:
                raise LinkedImageNotFound(src, 'is not a supported image')
        else:
            try:
                raw = self.docx.read(fname)
            except KeyError:
                raise LinkedImageNotFound(fname)
        base = base or image_filename(fname.rpartition('/')[-1]) or 'image'
        ext = what(None, raw) or base.rpartition('.')[-1] or 'jpeg'
        if ext == 'emf':
            # For an example, see: https://bugs.launchpad.net/bugs/1224849
            self.log(f'Found an EMF image: {fname}, trying to extract embedded raster image')
            from calibre.utils.wmf.emf import emf_unwrap

            try:
                raw = emf_unwrap(raw)
            except Exception:
                self.log.exception('Failed to extract embedded raster image from EMF')
            else:
                ext = 'png'
        base = base.rpartition('.')[0]
        if not base:
            base = 'image'
        base += '.' + ext
        return raw, base

    def unique_name(self, base: str) -> str:
        exists = frozenset(self.used.values())
        c = 1
        name = base
        while name in exists:
            n, e = base.rpartition('.')[0::2]
            name = f'{n}-{c}.{e}'
            c += 1
        return name

    def resize_image(self, raw: bytes, base: str, max_width: int, max_height: int) -> tuple[bytes, str, bool]:
        resized, img = resize_to_fit(raw, max_width, max_height)
        if resized:
            base, ext = os.path.splitext(base)
            base = base + f'-{max_width}x{max_height}{ext}'
            raw = image_to_data(img, fmt=ext[1:])
        return raw, base, resized

    def generate_filename(
        self, rid: str, base: str | None = None, rid_map: dict[str, str] | None = None, max_width: int | None = None, max_height: int | None = None
    ) -> str:
        rid_map = self.rid_map if rid_map is None else rid_map
        fname = rid_map[rid]
        key = (fname, max_width, max_height)
        ans = self.used.get(key)
        if ans is not None:
            return ans
        raw, base = self.read_image_data(fname, base=base)
        resized = False
        if max_width is not None and max_height is not None:
            raw, base, resized = self.resize_image(raw, base, max_width, max_height)
        name = self.unique_name(base)
        self.used[key] = name
        if max_width is not None and max_height is not None and not resized:
            okey = (fname, None, None)
            if okey in self.used:
                return self.used[okey]
            self.used[okey] = name
        with open(os.path.join(self.dest_dir, name), 'wb') as f:
            f.write(raw)
        self.all_images.add('images/' + name)
        return name

    def pic_to_img(self, pic: _Element, alt: str | None, parent: _Element, title: str | None) -> HtmlElement | None:
        XPath, get = self.namespace.XPath, self.namespace.get
        name = None
        link = None
        for hl in XPath('descendant::a:hlinkClick[@r:id]')(parent):
            link = {'id': cast('str', get(hl, 'r:id'))}  # the XPath ensures r:id exists
            tgt = hl.get('tgtFrame', None)
            if tgt:
                link['target'] = tgt
            title = hl.get('tooltip', None)
            if title:
                link['title'] = title

        for pr in XPath('descendant::pic:cNvPr')(pic):
            name = pr.get('name', None)
            if name:
                name = image_filename(name)
            alt = pr.get('descr') or alt
            for a in XPath('descendant::a:blip[@r:embed or @r:link]')(pic):
                # Prefer the SVG version of the image, falling back to the
                # raster version if the SVG cannot be read
                rids: list[str] = []
                for asvg in XPath(f'./a:extLst/a:ext[@uri="{SVG_BLIP_URI}"]/asvg:svgBlip[@r:embed or @r:link]')(a):
                    svg_rid = get(asvg, 'r:embed') or get(asvg, 'r:link')
                    if svg_rid and svg_rid in self.rid_map:
                        rids.append(svg_rid)
                        break
                rid = get(a, 'r:embed') or get(a, 'r:link')
                if rid and rid in self.rid_map and rid not in rids:
                    rids.append(rid)
                for rid in rids:
                    try:
                        src = self.generate_filename(rid, name)
                    except LinkedImageNotFound as err:
                        self.log.warn(f'Linked image: {err.fname} {err.reason}, ignoring')
                        continue
                    img = IMG(src=f'images/{src}')
                    img.set('alt', alt or 'Image')
                    if title:
                        img.set('title', title)
                    if link is not None:
                        self.links.append((img, link, self.rid_map))
                    return img

    def drawing_to_html(self, drawing: _Element, page: PageProperties) -> Iterator[HtmlElement]:
        XPath, get = self.namespace.XPath, self.namespace.get
        # First process the inline pictures
        for inline in XPath('./wp:inline')(drawing):
            style, alt, title = get_image_properties(inline, XPath, get)
            for pic in XPath('descendant::pic:pic')(inline):
                ans = self.pic_to_img(pic, alt, inline, title)
                if ans is not None:
                    if style:
                        ans.set('style', '; '.join(f'{k}: {v}' for k, v in style.items()))
                    yield ans

        # Now process the floats
        for anchor in XPath('./wp:anchor')(drawing):
            style, alt, title = get_image_properties(anchor, XPath, get)
            self.get_float_properties(anchor, style, page)
            for pic in XPath('descendant::pic:pic')(anchor):
                ans = self.pic_to_img(pic, alt, anchor, title)
                if ans is not None:
                    if style:
                        ans.set('style', '; '.join(f'{k}: {v}' for k, v in style.items()))
                    yield ans

    def pict_to_html(self, pict: _Element, page: PageProperties) -> Iterator[HtmlElement]:
        XPath, get = self.namespace.XPath, self.namespace.get
        # First see if we have an <hr>
        is_hr = len(pict) == 1 and get(pict[0], 'o:hr') in {'t', 'true'}
        if is_hr:
            style: dict[str, str] = {}
            hr = HR()
            try:
                pct = float(get(pict[0], 'o:hrpct', ''))
            except ValueError, TypeError, AttributeError:
                pass
            else:
                if pct > 0:
                    style['width'] = f'{pct:.3g}%'
            align = get(pict[0], 'o:hralign', 'center')
            if align in {'left', 'right'}:
                style['margin-left'] = '0' if align == 'left' else 'auto'
                style['margin-right'] = 'auto' if align == 'left' else '0'
            if style:
                hr.set('style', '; '.join((f'{k}:{v}' for k, v in style.items())))
            yield hr

        for imagedata in XPath('descendant::v:imagedata[@r:id]')(pict):
            rid = get(imagedata, 'r:id')
            if rid in self.rid_map:
                try:
                    src = self.generate_filename(rid)
                except LinkedImageNotFound as err:
                    self.log.warn(f'Linked image: {err.fname} {err.reason}, ignoring')
                    continue
                shape_style = get(imagedata.getparent(), 'style', '')
                img = IMG(src=f'images/{src}')
                alt = get(imagedata, 'o:title')
                img.set('alt', alt or 'Image')
                if 'position:absolute' in shape_style:
                    img.set('style', 'display: block')
                yield img

    def get_float_properties(self, anchor: _Element, style: dict[str, str], page: PageProperties) -> None:
        XPath, get = self.namespace.XPath, self.namespace.get
        if 'display' not in style:
            style['display'] = 'block'
        padding = get_image_margins(anchor)
        width = float(style.get('width', '100pt')[:-2])

        page_width = page.width - page.margin_left - page.margin_right
        if page_width <= 0:
            # Ignore margins
            page_width = page.width

        hpos = get_hpos(anchor, page_width, XPath, get, width / (2 * page_width))

        wrap_elem = None
        dofloat = False

        for child in reversed(anchor):
            tag = child.tag
            if not isinstance(tag, str):
                continue  # comments and processing instructions are not wrap elements
            bt = barename(tag)
            if bt in {'wrapNone', 'wrapSquare', 'wrapThrough', 'wrapTight', 'wrapTopAndBottom'}:
                wrap_elem = child
                dofloat = bt not in {'wrapNone', 'wrapTopAndBottom'}
                break

        if wrap_elem is not None:
            padding.update(get_image_margins(wrap_elem))
            wt = wrap_elem.get('wrapText', None)
            hpos = 0 if wt == 'right' else 1 if wt == 'left' else hpos
            if dofloat:
                style['float'] = 'left' if hpos < 0.65 else 'right'
            else:
                ml, mr = (None, None) if hpos < 0.34 else ('auto', None) if hpos > 0.65 else ('auto', 'auto')
                if ml is not None:
                    style['margin-left'] = ml
                if mr is not None:
                    style['margin-right'] = mr

        style.update(padding)

    def to_html(self, elem: _Element, page: PageProperties, docx: DOCX, dest_dir: str) -> Iterator[HtmlElement]:
        dest = os.path.join(dest_dir, 'images')
        if not os.path.exists(dest):
            os.mkdir(dest)
        self.dest_dir, self.docx = dest, docx
        tag = elem.tag
        assert isinstance(tag, str)  # elem is a w:drawing or w:pict element
        if tag.endswith('}drawing'):
            yield from self.drawing_to_html(elem, page)
        else:
            yield from self.pict_to_html(elem, page)


def test_linked_images(return_tests: bool = False) -> unittest.TestSuite | None:
    import shutil
    import tempfile
    import unittest
    from types import SimpleNamespace

    from calibre.ptempfile import PersistentTemporaryFile
    from calibre.utils.logging import DevNull

    class TestLinkedImages(unittest.TestCase):
        def setUp(self) -> None:
            self.tdir = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, self.tdir)
            self.docdir = os.path.join(self.tdir, 'doc')
            os.mkdir(self.docdir)
            docx_path = os.path.join(self.docdir, 'test.docx')
            with open(docx_path, 'wb'):
                pass
            self.png = b'\x89PNG\r\n\x1a\n' + b'\0' * 32
            self.images = Images(cast('DOCXNamespace', None), DevNull())
            self.images.docx = cast('DOCX', SimpleNamespace(name=docx_path))

        def write(self, path: str, data: bytes) -> str:
            with open(path, 'wb') as f:
                f.write(data)
            return 'file://' + ('/' if iswindows else '') + path.replace(os.sep, '/')

        def test_linked_images(self) -> None:
            os.mkdir(os.path.join(self.docdir, 'sub'))
            url = self.write(os.path.join(self.docdir, 'sub', 'a.png'), self.png)
            self.assertEqual(self.images.read_image_data(url)[0], self.png)
            # Files outside the folder containing the document are not allowed
            for url in (
                self.write(os.path.join(self.tdir, 'outside.png'), self.png),
                'file://' + self.docdir + '/../outside.png',
            ):
                self.assertRaises(LinkedImageNotFound, self.images.read_image_data, url)
            # Files that are not images are not allowed
            for data in (b'root:x:0:0:root:/root:/bin/sh\n', b'<?xml version="1.0"?><x><svg/></x>'):
                url = self.write(os.path.join(self.docdir, 'secret.txt'), data)
                with self.assertRaises(LinkedImageNotFound) as cm:
                    self.images.read_image_data(url)
                self.assertEqual(cm.exception.reason, 'is not a supported image')
            # Symlinks pointing outside the folder are not allowed
            if not iswindows:
                os.symlink(os.path.join(self.tdir, 'outside.png'), os.path.join(self.docdir, 'link.png'))
                self.assertRaises(LinkedImageNotFound, self.images.read_image_data, 'file://' + self.docdir + '/link.png')
            # No linked images when the document is directly in calibre's shared temp folder
            with PersistentTemporaryFile('.docx') as pt:
                pass
            self.addCleanup(os.remove, pt.name)
            self.images.docx = cast('DOCX', SimpleNamespace(name=pt.name))
            png_path = pt.name + '.png'
            url = self.write(png_path, self.png)
            self.addCleanup(os.remove, png_path)
            self.assertRaises(LinkedImageNotFound, self.images.read_image_data, url)
            # No linked images when the document is not a file on disk
            self.images.docx = cast('DOCX', SimpleNamespace(name='<stream>'))
            self.assertRaises(LinkedImageNotFound, self.images.read_image_data, 'file://' + self.docdir + '/sub/a.png')

    tests = unittest.defaultTestLoader.loadTestsFromTestCase(TestLinkedImages)
    if return_tests:
        return tests
    unittest.TextTestRunner(verbosity=4).run(tests)
    return None
