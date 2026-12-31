#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

import os
import re
import sys
from contextlib import suppress
from datetime import date
from string import Formatter
from typing import TYPE_CHECKING, Self, cast
from xml.sax.saxutils import escape

from lxml import etree

from calibre import guess_type, prepare_string_for_xml
from calibre.constants import iswindows
from calibre.ebooks.chardet import strip_encoding_declarations
from calibre.ebooks.metadata import fmt_sidx, rating_to_stars
from calibre.ebooks.metadata.sources.identify import urls_from_identifiers
from calibre.ebooks.oeb.base import XHTML, XHTML_NS, OEBBook, XPath, extract, urldefrag, urlnormalize, xml2text
from calibre.library.comments import comments_to_html, markdown
from calibre.utils.config import tweaks
from calibre.utils.date import as_local_time, format_date, is_date_undefined
from calibre.utils.icu import sort_key
from calibre.utils.localization import _, ngettext
from calibre.utils.resources import get_path as P

if TYPE_CHECKING:
    import unittest
    from collections.abc import Iterable, Iterator, Mapping, Sequence
    from optparse import Values

    from lxml.etree import _Element

    from calibre.customize.profiles import OutputProfile
    from calibre.ebooks.conversion.plumber import OptionValues
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.oeb.base import Manifest
    from calibre.utils.logging import Log

JACKET_XPATH = '//h:meta[@name="calibre-content" and @content="jacket"]'


class SafeFormatter(Formatter):
    def get_value(self, key: int | str, args: Sequence[object], kwargs: Mapping[str, object]) -> object:
        try:
            return Formatter.get_value(self, key, args, kwargs)
        except KeyError:
            return ''


class Base:
    oeb: OEBBook
    opts: Values | OptionValues
    log: Log

    def image_for(self, item: Manifest.Item, img: _Element) -> Manifest.Item | None:
        src = img.get('src')
        if not src:
            return None
        href = item.abshref(src)
        image = self.oeb.manifest.hrefs.get(href)
        if image is None:
            image = self.oeb.manifest.hrefs.get(urlnormalize(href))
        return image

    def is_image_used(self, image: Manifest.Item) -> bool:
        for item in self.oeb.spine:
            root = item.data
            if isinstance(root, etree._Element) and any(self.image_for(item, img) is image for img in XPath('//h:img[@src]')(root)):
                return True
        return False

    def remove_images(self, item: Manifest.Item, limit: int = 1) -> int:
        path = XPath('//h:img[@src]')
        removed = 0
        root = item.data
        assert isinstance(root, etree._Element)  # only called for spine items
        for img in path(root):
            if removed >= limit:
                break
            image = self.image_for(item, img)
            if image is not None:
                extract(img)  # preserves the tail text
                if not self.is_image_used(image):
                    self.oeb.manifest.remove(image)
                    self.oeb.guide.remove_by_href(image.href)
                removed += 1
        return removed


class RemoveFirstImage(Base):
    def remove_first_image(self) -> None:
        deleted_item = None
        for item in self.oeb.spine:
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are always (X)HTML documents
            if XPath(JACKET_XPATH)(root):
                continue
            removed = self.remove_images(item)
            if removed > 0:
                self.log('Removed first image')
                body = XPath('//h:body')(root)
                if body:
                    raw = xml2text(body[0]).strip()
                    imgs = XPath('//h:img|//svg:svg')(root)
                    if not raw and not imgs:
                        self.log(f'Removing {item.href} as it has no content')
                        self.oeb.manifest.remove(item)
                        deleted_item = item
                break
        else:
            self.log.warn('Could not find first image to remove')
        if deleted_item is not None:
            for item in list(self.oeb.toc):
                href = urldefrag(item.href)[0]
                if href == deleted_item.href:
                    self.oeb.toc.remove(item)
            self.oeb.guide.remove_by_href(deleted_item.href)

    def __call__(self, oeb: OEBBook, opts: Values | OptionValues, metadata: Metadata) -> None:
        """
        Add metadata in jacket.xhtml if specified in opts
        If not specified, remove previous jacket instance
        """
        self.oeb, self.opts, self.log = oeb, opts, oeb.log
        if opts.remove_first_image:
            self.remove_first_image()


class Jacket(Base):
    """
    Book jacket manipulation. Remove first image and insert comments at start of
    book.
    """

    def __init__(self, allow_local_images: bool = True) -> None:
        # When False, images referenced via file:// URLs in the metadata are
        # not embedded, used when the metadata comes from untrusted users,
        # for example, conversions started via the content server.
        self.allow_local_images = allow_local_images

    def insert_metadata(self, mi: Metadata) -> None:
        self.log('Inserting metadata into book...')

        try:
            tags = list(map(str, self.oeb.metadata.subject))
        except Exception:
            tags = []

        try:
            comments = str(self.oeb.metadata.description[0])
        except Exception:
            comments = ''

        try:
            title = str(self.oeb.metadata.title[0])
        except Exception:
            title = _('Unknown')

        try:
            authors = list(map(str, self.oeb.metadata.creator))
        except Exception:
            authors = [_('Unknown')]

        root = render_jacket(
            mi,
            self.opts.output_profile,
            alt_title=title,
            alt_tags=tags,
            alt_authors=authors,
            alt_comments=comments,
            rescale_fonts=True,
            smarten_punctuation=self.opts.smarten_punctuation,
        )
        id, href = self.oeb.manifest.generate('calibre_jacket', 'jacket.xhtml')

        jacket = self.oeb.manifest.add(id, href, cast('str', guess_type(href)[0]), data=root)
        self.oeb.spine.insert(0, jacket, True)
        self.oeb.inserted_metadata_jacket = jacket
        for img, path in referenced_images(root):
            if not self.allow_local_images:
                self.oeb.log.warn(f'Not embedding referenced local image {path} into jacket as local images are not allowed')
                extract(img)
                continue
            self.oeb.log(f'Embedding referenced image {path} into jacket')
            ext = path.rpartition('.')[-1].lower()
            item_id, href = self.oeb.manifest.generate('jacket_image', 'jacket_img.' + ext)
            with open(path, 'rb') as f:
                item = self.oeb.manifest.add(item_id, href, cast('str', guess_type(href)[0]), data=f.read())
            item.unload_data_from_memory()
            img.set('src', jacket.relhref(item.href))

    def remove_existing_jacket(self) -> None:
        for x in self.oeb.spine[:4]:
            root = x.data
            assert isinstance(root, etree._Element)  # spine items are always (X)HTML documents
            if XPath(JACKET_XPATH)(root):
                self.remove_images(x, limit=sys.maxsize)
                self.oeb.manifest.remove(x)
                self.log('Removed existing jacket')
                break

    def __call__(self, oeb: OEBBook, opts: Values | OptionValues, metadata: Metadata) -> None:
        """
        Add metadata in jacket.xhtml if specified in opts
        If not specified, remove previous jacket instance
        """
        self.oeb, self.opts, self.log = oeb, opts, oeb.log
        self.remove_existing_jacket()
        if opts.insert_metadata:
            self.insert_metadata(metadata)


# Render Jacket {{{


def get_rating(rating: float | str | None, rchar: str, e_rchar: str) -> str:
    ans = ''
    try:
        num = float(rating) / 2  # ty: ignore[invalid-argument-type] None raises and is handled below
    except Exception:
        return ans
    num = max(0, num)
    num = min(num, 5)
    if num < 1:
        return ans

    ans = f'{rchar * int(num)}{e_rchar * (5 - int(num))}'
    return ans


class Series(str):
    roman: str
    name: str
    number: str
    roman_number: str

    def __new__(cls, series: str | None, series_index: float | str | None) -> Self:
        if series and series_index is not None:
            roman = _('{1} of <em>{0}</em>').format(escape(series), escape(fmt_sidx(series_index, use_roman=True)))
            combined = _('{1} of <em>{0}</em>').format(escape(series), escape(fmt_sidx(series_index, use_roman=False)))
        else:
            combined = roman = escape(series or '')
        s = str.__new__(cls, combined)
        s.roman = roman
        s.name = escape(series or '')
        s.number = escape(fmt_sidx(series_index or 1.0, use_roman=False))
        s.roman_number = escape(fmt_sidx(series_index or 1.0, use_roman=True))
        return s


class Timestamp:
    def __init__(self, dt: date | None, render_template: str | None) -> None:
        self.dt = as_local_time(dt)
        self.is_date_undefined = dt is None or is_date_undefined(dt)
        self.default_render = '' if self.is_date_undefined else escape(format_date(self.dt, render_template))  # ty: ignore[invalid-argument-type] dt is not None here

    def __repr__(self) -> str:
        return self.default_render

    __str__ = __repr__

    def __bool__(self) -> bool:
        return bool(self.default_render)

    def __getattr__(self, template: str) -> str:
        with suppress(Exception):
            if not self.is_date_undefined:
                return escape(format_date(self.dt, template))  # ty: ignore[invalid-argument-type] dt is not None here
        return ''


class Tags(str):
    tags_list: list[str]
    alphabetical: str

    def __new__(cls, tags: Iterable[str] | None, output_profile: OutputProfile) -> Self:
        tags = [escape(x) for x in tags or () if x]
        t = str.__new__(cls, ', '.join(tags))
        t.alphabetical = ', '.join(sorted(tags, key=sort_key))
        t.tags_list = tags
        return t


def postprocess_jacket(root: _Element, output_profile: OutputProfile, has_data: dict[str, bool]) -> None:
    # Post-process the generated html to strip out empty header items

    def extract(tag: _Element) -> None:
        parent = cast('_Element', tag.getparent())  # the cbj_* elements in the template are never the root
        idx = parent.index(tag)
        parent.remove(tag)
        if tag.tail:
            if idx == 0:
                parent.text = (parent.text or '') + tag.tail
            else:
                if idx >= len(parent):
                    idx = -1
                parent[-1].tail = (parent[-1].tail or '') + tag.tail

    def extract_class(cls: str) -> None:
        for tag in root.xpath('//*[@class="_"]'.replace('_', cls)):
            extract(tag)

    for key in 'series rating tags'.split():
        if not has_data[key]:
            extract_class('cbj_' + key)
    if not has_data['pubdate']:
        extract_class('cbj_pubdata')
    if output_profile.short_name != 'kindle':
        extract_class('cbj_kindle_banner_hr')


class Attributes:
    def __getattr__(self, name: str) -> str:
        return 'none'


class Identifiers:
    def __init__(self, idents: Mapping[str, str] | None) -> None:
        self.identifiers = idents or {}
        self.display = Attributes()
        for k in self.identifiers:
            setattr(self.display, k, 'initial')
        links: list[str] = []
        for x in urls_from_identifiers(self.identifiers):
            name, id_typ, id_val, url = (prepare_string_for_xml(e, True) for e in x)
            links.append(f'<a href="{url}" title="{id_typ}:{id_val}">{name}</a>')
        self.links = ', '.join(links)
        setattr(self.display, 'links', 'initial' if self.links else 'none')

    def __getattr__(self, name: str) -> str:
        return self.identifiers.get(name, '')


def render_jacket(
    mi: Metadata,
    output_profile: OutputProfile,
    alt_title: str = _('Unknown'),
    alt_tags: Iterable[str] | None = None,
    alt_comments: str = '',
    alt_publisher: str = '',
    rescale_fonts: bool = False,
    alt_authors: Iterable[str] | None = None,
    smarten_punctuation: bool = False,
) -> _Element:
    if alt_tags is None:
        alt_tags = []
    css = P('jacket/stylesheet.css', data=True).decode('utf-8')
    template = P('jacket/template.xhtml', data=True).decode('utf-8')

    template = re.sub(r'<!--.*?-->', '', template, flags=re.DOTALL)
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.DOTALL)

    try:
        title_str = alt_title if mi.is_null('title') else mi.title
    except Exception:
        title_str = _('Unknown')
    title_str = escape(title_str)
    title = f'<span class="title">{title_str}</span>'

    series = Series(mi.series, mi.series_index)
    try:
        publisher = mi.publisher if not mi.is_null('publisher') else alt_publisher
    except Exception:
        publisher = ''
    assert publisher is not None  # not null
    publisher = escape(publisher)

    pubdate = timestamp = None
    with suppress(Exception):
        if not is_date_undefined(mi.pubdate):
            pubdate = mi.pubdate
    with suppress(Exception):
        if not is_date_undefined(mi.timestamp):
            timestamp = mi.timestamp

    rating = get_rating(mi.rating, output_profile.ratings_char, output_profile.empty_ratings_char)

    tags = Tags((mi.tags or alt_tags), output_profile)

    comments = mi.comments or alt_comments
    comments = comments.strip()
    if comments:
        comments = comments_to_html(comments)

    orig = mi.authors
    if mi.is_null('authors'):
        mi.authors = list(alt_authors or (_('Unknown'),))
    try:
        author = mi.format_authors()
    except Exception:
        author = ''
    mi.authors = orig
    author = escape(author)
    has_data: dict[str, bool] = {}

    def generate_html(comments: str) -> str:
        display = Attributes()
        args: dict[str, object] = {
            'xmlns': XHTML_NS,
            'title_str': title_str,
            'identifiers': Identifiers(mi.identifiers),
            'css': css,
            'title': title,
            'author': author,
            'publisher': publisher,
            'publisher_label': _('Publisher'),
            'pubdate_label': _('Published'),
            'pubdate': Timestamp(pubdate, tweaks['gui_pubdate_display_format']),
            'series_label': ngettext('Series', 'Series', 1),
            'series': series,
            'rating_label': _('Rating'),
            'rating': rating,
            'tags_label': _('Tags'),
            'tags': tags,
            'timestamp': Timestamp(timestamp, tweaks['gui_timestamp_display_format']),
            'timestamp_label': _('Date'),
            'comments': comments,
            'footer': '',
            'display': display,
            'searchable_tags': ' '.join(escape(t) + 'ttt' for t in tags.tags_list),
        }
        for key in mi.custom_field_keys():
            m = mi.get_user_metadata(key, False) or {}
            try:
                display_name, val = mi.format_field_extended(key)[:2]
                dkey = key.replace('#', '_')
                dt = m.get('datatype')
                if dt == 'series':
                    sval, sidx = mi.get(key), mi.get(key + '_index')
                    assert sval is None or isinstance(sval, str)
                    assert sidx is None or isinstance(sidx, (int, float, str))
                    args[dkey] = Series(sval, sidx)
                elif dt == 'rating':
                    rval = mi.get(key)
                    assert rval is None or isinstance(rval, (int, float))
                    args[dkey] = rating_to_stars(rval, m.get('display', {}).get('allow_half_stars', False))
                elif dt == 'datetime':
                    dval = mi.get(key)
                    assert dval is None or isinstance(dval, date)
                    args[dkey] = Timestamp(dval, m.get('display', {}).get('date_format', 'dd MMM yyyy'))
                elif dt == 'comments':
                    val = val or ''
                    ctype = m.get('display', {}).get('interpret_as') or 'html'
                    if ctype == 'long-text':
                        val = f'<pre style="white-space:pre-wrap">{escape(val)}</pre>'
                    elif ctype == 'short-text':
                        val = f'<span>{escape(val)}</span>'
                    elif ctype == 'markdown':
                        val = markdown(val)
                    else:
                        val = comments_to_html(val)
                    args[dkey] = val
                elif dt == 'composite':
                    val = val or ''
                    # if the column is marked as containing html, use it
                    # unchanged. Otherwise treat it as a comment.
                    if not m.get('display', {}).get('contains_html', False):
                        val = comments_to_html(val)
                    args[dkey] = val
                else:
                    args[dkey] = escape(val)  # ty: ignore[invalid-argument-type] None raises and is skipped by the except below
                args[dkey + '_label'] = escape(display_name)  # ty: ignore[invalid-argument-type] None raises and is skipped by the except below
                setattr(display, dkey, 'none' if mi.is_null(key) else 'initial')
            except Exception:
                # if the val (custom column contents) is None, don't add to args
                pass

        if False:
            print('Custom column values available in jacket template:')
            for key, values in args.items():
                if key.startswith('_') and not key.endswith('_label'):
                    print(' {}: {}'.format('#' + key[1:], values))

        # Used in the comment describing use of custom columns in templates
        # Don't change this unless you also change it in template.xhtml
        args['_genre_label'] = args.get('_genre_label', '{_genre_label}')
        args['_genre'] = args.get('_genre', '{_genre}')
        has_data['series'] = bool(series)
        has_data['tags'] = bool(tags)
        has_data['rating'] = bool(rating)
        has_data['pubdate'] = bool(pubdate)
        has_data['timestamp'] = bool(timestamp)
        has_data['publisher'] = bool(publisher)
        for k, v in has_data.items():
            setattr(display, k, 'initial' if v else 'none')
        setattr(display, 'title', 'initial')
        if mi.identifiers:
            setattr(display, 'identifiers', 'initial')

        formatter = SafeFormatter()
        generated_html = formatter.format(template, **args)

        return strip_encoding_declarations(generated_html)

    from calibre.ebooks.oeb.polish.parsing import parse

    raw = generate_html(comments)
    if smarten_punctuation:
        from calibre.ebooks.conversion.preprocess import smarten_punctuation as sp

        raw = sp(raw)
    root = parse(raw, line_numbers=False, force_html5_parse=True)

    if rescale_fonts:
        # We ensure that the conversion pipeline will set the font sizes for
        # text in the jacket to the same size as the font sizes for the rest of
        # the text in the book. That means that as long as the jacket uses
        # relative font sizes (em or %), the post conversion font size will be
        # the same as for text in the main book. So text with size x em will
        # be rescaled to the same value in both the jacket and the main content.
        #
        # We cannot use data-calibre-rescale 100 on the body tag as that will just
        # give the body tag a font size of 1em, which is useless.
        for body in root.xpath('//*[local-name()="body"]'):
            fw = body.makeelement(XHTML('div'))
            fw.set('data-calibre-rescale', '100')
            for child in body:
                fw.append(child)
            body.append(fw)
    postprocess_jacket(root, output_profile, has_data)
    from calibre.ebooks.oeb.polish.pretty import pretty_html_tree

    pretty_html_tree(None, root)
    return root


# }}}


def linearize_jacket(oeb: OEBBook) -> None:
    for x in oeb.spine[:4]:
        root = x.data
        assert isinstance(root, etree._Element)  # spine items are always (X)HTML documents
        if XPath(JACKET_XPATH)(root):
            for e in XPath('//h:table|//h:tr|//h:th')(root):
                e.tag = XHTML('div')
            for e in XPath('//h:td')(root):
                e.tag = XHTML('span')
            break


def is_local_raster_image(path: str) -> bool:
    "Return True iff path is a regular file whose contents are a raster image"
    from calibre.utils.imghdr import what

    if not os.path.isfile(path):
        return False
    try:
        fmt = what(path)
    except OSError:
        return False
    return fmt not in (None, 'svg')


def referenced_images(root: _Element) -> Iterator[tuple[_Element, str]]:
    # The comments can contain references to local images, see the comments
    # editor. Only embed actual raster images, to prevent comments set by
    # untrusted users (for example via the content server) from leaking
    # arbitrary files into converted books.
    for img in XPath('//h:img[@src]')(root):
        src = img.get('src')
        if src.startswith('file://'):
            path = src[7:]
            if iswindows and path.startswith('/'):
                path = path[1:]
            if is_local_raster_image(path):
                yield img, path


def find_tests() -> unittest.TestSuite:
    import unittest
    from optparse import Values

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.oeb.base import XHTML_MIME

    class JacketTest(unittest.TestCase):
        def test_empty_tags_in_jacket(self) -> None:
            from calibre.customize.ui import output_profiles

            profile = next(iter(output_profiles()))
            self.assertEqual(Tags(['a', '', 'b'], profile), 'a, b')
            self.assertEqual(Tags([''], profile).tags_list, [])

        def test_remove_first_image(self) -> None:
            from calibre.utils.logging import default_log

            oeb = OEBBook(default_log)
            for name in ('first.png', 'other.png'):
                oeb.manifest.add(name, name, 'image/png', data=b'x')
            bodies = (
                '<p>a<img src="first.png"/>tail<img src="other.png"/></p><p><img src="first.png" alt="2"/></p>',
                '<p><img src="other.png"/></p>',
            )
            for i, body in enumerate(bodies):
                html = f'<html xmlns="{XHTML_NS}"><head><title>t</title></head><body>{body}</body></html>'
                oeb.spine.add(oeb.manifest.add(f'i{i}', f'd{i}.html', XHTML_MIME, data=html))

            def remove_first() -> None:
                RemoveFirstImage()(oeb, Values({'remove_first_image': True}), Metadata(None))

            remove_first()
            root = oeb.spine[0].data
            assert isinstance(root, etree._Element)
            self.assertEqual(xml2text(XPath('//h:body')(root)[0]).strip(), 'atail')
            self.assertEqual([x.get('src') for x in XPath('//h:img')(root)], ['other.png', 'first.png'])
            self.assertIn('first.png', oeb.manifest.hrefs)
            remove_first()
            remove_first()
            self.assertNotIn('first.png', oeb.manifest.hrefs)
            self.assertIn('other.png', oeb.manifest.hrefs)

        def test_local_images_in_comments(self) -> None:
            import io
            import tempfile

            from PIL import Image

            from calibre.customize.ui import output_profiles
            from calibre.utils.logging import DevNull

            profile = next(iter(output_profiles()))
            with tempfile.TemporaryDirectory() as tdir:
                img_path = os.path.join(tdir, 'local.png')
                buf = io.BytesIO()
                Image.new('RGB', (2, 2)).save(buf, 'PNG')
                with open(img_path, 'wb') as f:
                    f.write(buf.getvalue())
                not_image = os.path.join(tdir, 'secret.png')
                with open(not_image, 'wb') as f:
                    f.write(b'not an image')
                prefix = 'file:///' if iswindows else 'file://'

                def jacket_images(allow_local_images: bool) -> tuple[list[str], list[str]]:
                    oeb = OEBBook(DevNull())
                    html = f'<html xmlns="{XHTML_NS}"><head><title>t</title></head><body><p>x</p></body></html>'
                    oeb.spine.add(oeb.manifest.add('i0', 'd0.html', XHTML_MIME, data=html))
                    mi = Metadata('title')
                    mi.comments = f'<p>c<img src="{prefix}{img_path}"/><img src="{prefix}{not_image}"/></p>'
                    opts = Values({'insert_metadata': True, 'output_profile': profile, 'smarten_punctuation': False})
                    Jacket(allow_local_images=allow_local_images)(oeb, opts, mi)
                    root = oeb.spine[0].data
                    assert isinstance(root, etree._Element)
                    srcs = [x.get('src') for x in XPath('//h:img')(root)]
                    return srcs, [x.href for x in oeb.manifest if x.href.startswith('jacket_img')]

                srcs, hrefs = jacket_images(True)
                self.assertEqual(hrefs, ['jacket_img.png'])
                self.assertEqual(srcs, ['jacket_img.png', prefix + not_image])
                srcs, hrefs = jacket_images(False)
                self.assertEqual(hrefs, [])
                self.assertEqual(srcs, [prefix + not_image])

    return unittest.defaultTestLoader.loadTestsFromTestCase(JacketTest)
