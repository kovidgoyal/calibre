# License: GPLv3 Copyright: 2011, John Schember <john@nachtimwald.com>

"""
Transform OEB content into a single (more or less) HTML file.
"""

import os
import re
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urldefrag
from xml.sax.saxutils import escape

from kgcss import Stylesheet, parse_style, replace_urls
from lxml import etree, html

from calibre.ebooks.oeb.base import OEB_IMAGES, SVG_NS, XHTML, XHTML_NS, XLINK, barename, iter_srcset, namespace, rewrite_idrefs, rewrite_links, urlnormalize
from calibre.ebooks.oeb.stylizer import Stylizer
from calibre.utils.localization import _
from calibre.utils.logging import default_log

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import Manifest, OEBBook
    from calibre.utils.logging import Log

ATTRIBUTE_ENTITIES = {'"': '&quot;', "'": '&apos;'}
SELF_CLOSING_TAGS = {'area', 'base', 'basefont', 'br', 'hr', 'input', 'img', 'link', 'meta'}


def srcset_candidate_size(descriptors: str) -> float:
    # The width or pixel density of a candidate, which is 1x when unspecified
    m = re.match(r'(\d*\.?\d+)[wx](?:\s|$)', descriptors)
    return 1.0 if m is None else float(m.group(1))


class OEB2HTML:
    """
    Base class. All subclasses should implement dump_text to actually transform
    content. Also, callers should use oeb2html to get the transformed html.
    links and images can be retrieved after calling oeb2html to get the mapping
    of OEB links and images to the new names used in the html returned by oeb2html.
    Images will always be referenced as if they are in an images folder.

    Use get_css to get the CSS classes for the OEB document as a string.
    """

    def __init__(self, log: Log | None = None) -> None:
        self.log = default_log if log is None else log
        self.links: dict[str, str] = {}
        self.images: dict[str, str] = {}
        self.fonts: dict[str, str] = {}

    def oeb2html(self, oeb_book: OEBBook, opts: Values) -> str:
        self.log.info('Converting OEB book to HTML...')
        self.opts = opts
        try:
            self.book_title = str(oeb_book.metadata.title[0])
        except Exception:
            self.book_title = _('Unknown')
        self.links = {}
        self.images = {}
        self.fonts = {}
        self.base_hrefs = [item.href for item in oeb_book.spine]
        self.map_resources(oeb_book)

        return self.mlize_spine(oeb_book)

    def mlize_spine(self, oeb_book: OEBBook) -> str:
        output = [(f'<html><head><meta http-equiv="Content-Type" content="text/html;charset=utf-8" /><title>{escape(self.book_title)}</title></head><body>')]
        for item in oeb_book.spine:
            self.log.debug(f'Converting {item.href} to HTML...')
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            self.rewrite_ids(root, item)
            rewrite_links(root, partial(self.rewrite_link, page=item))
            stylizer = Stylizer(root, item.href, oeb_book, self.opts)
            body = root.find(XHTML('body'))
            assert body is not None
            output += self.dump_text(body, stylizer, item)
            output.append('\n\n')
        output.append('</body></html>')
        return ''.join(output)

    def dump_text(self, elem: _Element, stylizer: Stylizer, page: Manifest.Item) -> list[str]:
        raise NotImplementedError

    def get_link_id(self, href: str, id: str = '') -> str:
        if id:
            href += f'#{id}'
        if href not in self.links:
            self.links[href] = f'#calibre_link-{len(self.links.keys())}'
        return self.links[href]

    def map_resources(self, oeb_book: OEBBook) -> None:
        from operator import attrgetter

        images = sorted((item for item in oeb_book.manifest if item.media_type in OEB_IMAGES), key=attrgetter('href'))
        for item in images:
            if item.href not in self.images:
                ext = os.path.splitext(item.href)[1]
                fname = f'{len(self.images):06d}{ext}'
                self.images[item.href] = fname
        from calibre.ebooks.oeb.polish.utils import OEB_FONTS

        fonts = sorted((item for item in oeb_book.manifest if item.media_type in OEB_FONTS), key=attrgetter('href'))
        for item in fonts:
            if item.href not in self.fonts:
                ext = os.path.splitext(item.href)[1]
                fname = f'{len(self.fonts):06d}{ext}'
                self.fonts[item.href] = fname

        for item in oeb_book.spine:
            self.get_link_id(item.href)
            data = item.data
            assert isinstance(data, etree._Element)  # spine items are parsed (X)HTML documents
            root = data.find(XHTML('body'))
            assert root is not None
            link_attrs = set(html.defs.link_attrs)  # type: ignore
            link_attrs.add(XLINK('href'))
            for el in root.iter():
                attribs = el.attrib
                try:
                    if not isinstance(el.tag, (str, bytes)):
                        continue
                except Exception:
                    continue
                for attr in attribs:
                    if attr in link_attrs:
                        href = item.abshref(attribs[attr])
                        href, id = urldefrag(href)
                        if href in self.base_hrefs:
                            self.get_link_id(href, id)

    def rewrite_link(self, url: str, page: Manifest.Item | None = None) -> str:
        if not page:
            return url
        return self.map_absolute_link(page.abshref(urlnormalize(url))) or url

    def set_missing_image_sources(self, root: _Element, page: Manifest.Item) -> None:
        # Text output can use one image per tag. Pick the largest packaged candidate before
        # rewriting links, when a missing URL cannot be mistaken for a generated name.
        for img in root.iter(XHTML('img')):
            if img.get('src', '').strip():
                continue
            img.attrib.pop('src', None)  # An empty src would become a link to the page.
            candidates = [
                (url, descriptors) for url, _offset, descriptors in iter_srcset(img.get('srcset', '')) if page.abshref(urlnormalize(url)) in self.images
            ]
            if candidates:
                img.set('src', max(candidates, key=lambda c: srcset_candidate_size(c[1]))[0])

    def map_absolute_link(self, abs_url: str) -> str:
        """Map a URL relative to the root of the book to its location in the output, returning an empty string if it is not a known resource"""
        if abs_url in self.images:
            return f'images/{self.images[abs_url]}'
        if abs_url in self.links:
            return self.links[abs_url]
        if abs_url in self.fonts:
            return f'fonts/{self.fonts[abs_url]}'
        return ''

    def rewrite_ids(self, root: _Element, page: Manifest.Item) -> None:
        for el in root.iter():
            try:
                tag = el.tag
            except UnicodeDecodeError:
                continue
            if tag == XHTML('body'):
                el.attrib['id'] = self.get_link_id(page.href)[1:]
                continue
            if 'id' in el.attrib:
                el.attrib['id'] = self.get_link_id(page.href, el.attrib['id'])[1:]
        rewrite_idrefs(root, lambda eid: self.links.get(f'{page.href}#{eid}', '#' + eid)[1:])

    def get_css(self, oeb_book: OEBBook) -> str:
        css = ''
        for item in oeb_book.manifest:
            sheet = item.data
            if isinstance(sheet, Stylesheet):
                replace_urls(sheet, partial(self.rewrite_link, page=item))
                css += sheet.css_text + '\n\n'
        return css

    def rewrite_style_urls(self, style_text: str) -> str:
        # The stylizer has already made the URLs in computed styles relative to
        # the root of the book
        if 'url(' not in style_text:
            return style_text
        decl = parse_style(style_text)
        replace_urls(decl, lambda url: self.map_absolute_link(urlnormalize(url)) or url)
        return '; '.join(prop.css_text.rstrip(';') for prop in decl)

    def prepare_string_for_html(self, raw: str) -> str:
        raw = escape(raw)
        raw = raw.replace('\u00ad', '&shy;')
        raw = raw.replace('\u2014', '&mdash;')
        raw = raw.replace('\u2013', '&ndash;')
        raw = raw.replace('\u00a0', '&nbsp;')
        return raw


class OEB2HTMLNoCSSizer(OEB2HTML):
    """
    This will remap a small number of CSS styles to equivalent HTML tags.
    """

    def dump_text(self, elem: _Element, stylizer: Stylizer, page: Manifest.Item) -> list[str]:
        """
        @elem: The element in the etree that we are working on.
        @stylizer: The style information attached to the element.
        """

        # We can only processes tags. If there isn't a tag return any text.
        if not isinstance(elem.tag, str) or namespace(elem.tag) not in (XHTML_NS, SVG_NS):
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) in (XHTML_NS, SVG_NS) and elem.tail:
                return [self.prepare_string_for_html(elem.tail)]
            return ['']

        # Setup our variables.
        text = ['']
        style = stylizer.style(elem)
        tags: list[str] = []
        tag = barename(elem.tag)
        attribs = elem.attrib

        if tag == 'body':
            tag = 'div'
        tags.append(tag)

        # Ignore anything that is set to not be displayed.
        if style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden':
            return [self.prepare_string_for_html(elem.tail)] if elem.tail else ['']

        # Remove attributes we won't want.
        if 'class' in attribs:
            del attribs['class']
        if 'style' in attribs:
            del attribs['style']

        # Turn the rest of the attributes into a string we can write with the tag.
        at = ''
        for k, v in attribs.items():
            k = k.split('}')[-1]
            at += f' {k}="{escape(v, ATTRIBUTE_ENTITIES)}"'

        # Write the tag.
        text.append(f'<{tag}{at}')
        if tag in SELF_CLOSING_TAGS:
            text.append(' />')
        else:
            text.append('>')

        # Turn styles into tags.
        if style['font-weight'] in ('bold', 'bolder'):
            text.append('<b>')
            tags.append('b')
        if style['font-style'] == 'italic':
            text.append('<i>')
            tags.append('i')
        if style['text-decoration'] == 'underline':
            text.append('<u>')
            tags.append('u')
        if style['text-decoration'] == 'line-through':
            text.append('<s>')
            tags.append('s')

        # Process tags that contain text.
        if hasattr(elem, 'text') and elem.text:
            text.append(self.prepare_string_for_html(elem.text))

        # Recurse down into tags within the tag we are in.
        for item in elem:
            text += self.dump_text(item, stylizer, page)

        # Close all open tags.
        tags.reverse()
        for t in tags:
            if t not in SELF_CLOSING_TAGS:
                text.append(f'</{t}>')

        # Add the text that is outside of the tag.
        if hasattr(elem, 'tail') and elem.tail:
            text.append(self.prepare_string_for_html(elem.tail))

        return text


class OEB2HTMLInlineCSSizer(OEB2HTML):
    """
    Turns external CSS classes into inline style attributes.
    """

    def dump_text(self, elem: _Element, stylizer: Stylizer, page: Manifest.Item) -> list[str]:
        """
        @elem: The element in the etree that we are working on.
        @stylizer: The style information attached to the element.
        """

        # We can only processes tags. If there isn't a tag return any text.
        if not isinstance(elem.tag, str) or namespace(elem.tag) not in (XHTML_NS, SVG_NS):
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) in (XHTML_NS, SVG_NS) and elem.tail:
                return [self.prepare_string_for_html(elem.tail)]
            return ['']

        # Setup our variables.
        text = ['']
        style = stylizer.style(elem)
        tags: list[str] = []
        tag = barename(elem.tag)
        attribs = elem.attrib

        style_a = self.rewrite_style_urls(f'{style}')
        if tag == 'body':
            # Change the body to a div so we can merge multiple files.
            tag = 'div'
            # Add page-break-brefore: always because renders typically treat a new file (we're merging files)
            # as a page break and remove all other page break types that might be set.
            style_a = 'page-break-before: always; {}'.format(re.sub(r'page-break-[^:]+:[^;]+;?', '', style_a))
        # Remove unnecessary spaces.
        style_a = re.sub(r'\s{2,}', ' ', style_a).strip()
        tags.append(tag)

        # Remove attributes we won't want.
        if 'class' in attribs:
            del attribs['class']
        if 'style' in attribs:
            del attribs['style']

        # Turn the rest of the attributes into a string we can write with the tag.
        at = ''
        for k, v in attribs.items():
            k = k.split('}')[-1]
            at += f' {k}="{escape(v, ATTRIBUTE_ENTITIES)}"'

        # Turn style into strings for putting in the tag.
        style_t = ''
        if style_a:
            style_t = ' style="{}"'.format(escape(style_a.replace('"', "'")))

        # Write the tag.
        text.append(f'<{tag}{at}{style_t}')
        if tag in SELF_CLOSING_TAGS:
            text.append(' />')
        else:
            text.append('>')

        # Process tags that contain text.
        if hasattr(elem, 'text') and elem.text:
            text.append(self.prepare_string_for_html(elem.text))

        # Recurse down into tags within the tag we are in.
        for item in elem:
            text += self.dump_text(item, stylizer, page)

        # Close all open tags.
        tags.reverse()
        for t in tags:
            if t not in SELF_CLOSING_TAGS:
                text.append(f'</{t}>')

        # Add the text that is outside of the tag.
        if hasattr(elem, 'tail') and elem.tail:
            text.append(self.prepare_string_for_html(elem.tail))

        return text


class OEB2HTMLClassCSSizer(OEB2HTML):
    """
    Use CSS classes. css_style option can specify whether to use
    inline classes (style tag in the head) or reference an external
    CSS file called style.css.
    """

    def mlize_spine(self, oeb_book: OEBBook) -> str:
        output: list[str] = []
        for item in oeb_book.spine:
            self.log.debug(f'Converting {item.href} to HTML...')
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            self.rewrite_ids(root, item)
            rewrite_links(root, partial(self.rewrite_link, page=item))
            stylizer = Stylizer(root, item.href, oeb_book, self.opts)
            body = root.find(XHTML('body'))
            assert body is not None
            output += self.dump_text(body, stylizer, item)
            output.append('\n\n')
        if self.opts.htmlz_class_style == 'external':
            css = '<link href="style.css" rel="stylesheet" type="text/css" />'
        else:
            css = '<style type="text/css">' + self.get_css(oeb_book) + '</style>'
        title = f'<title>{escape(self.book_title)}</title>'
        output = (
            ['<html><head><meta http-equiv="Content-Type" content="text/html;charset=utf-8" />']
            + [css]
            + [title, '</head><body>']
            + output
            + ['</body></html>']
        )
        return ''.join(output)

    def dump_text(self, elem: _Element, stylizer: Stylizer, page: Manifest.Item) -> list[str]:
        """
        @elem: The element in the etree that we are working on.
        @stylizer: The style information attached to the element.
        """

        # We can only processes tags. If there isn't a tag return any text.
        if not isinstance(elem.tag, str) or namespace(elem.tag) not in (XHTML_NS, SVG_NS):
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) in (XHTML_NS, SVG_NS) and elem.tail:
                return [self.prepare_string_for_html(elem.tail)]
            return ['']

        # Setup our variables.
        text = ['']
        tags: list[str] = []
        tag = barename(elem.tag)
        attribs = elem.attrib

        if tag == 'body':
            tag = 'div'
        tags.append(tag)

        # Remove attributes we won't want.
        if 'style' in attribs:
            del attribs['style']

        # Turn the rest of the attributes into a string we can write with the tag.
        at = ''
        for k, v in attribs.items():
            k = k.split('}')[-1]
            at += f' {k}="{escape(v, ATTRIBUTE_ENTITIES)}"'

        # Write the tag.
        text.append(f'<{tag}{at}')
        if tag in SELF_CLOSING_TAGS:
            text.append(' />')
        else:
            text.append('>')

        # Process tags that contain text.
        if hasattr(elem, 'text') and elem.text:
            text.append(self.prepare_string_for_html(elem.text))

        # Recurse down into tags within the tag we are in.
        for item in elem:
            text += self.dump_text(item, stylizer, page)

        # Close all open tags.
        tags.reverse()
        for t in tags:
            if t not in SELF_CLOSING_TAGS:
                text.append(f'</{t}>')

        # Add the text that is outside of the tag.
        if hasattr(elem, 'tail') and elem.tail:
            text.append(self.prepare_string_for_html(elem.tail))

        return text


def find_tests() -> unittest.TestSuite:
    import unittest

    class OEB2HTMLTest(unittest.TestCase):
        def test_txt_image_reference(self) -> None:
            from unittest.mock import Mock

            c = OEB2HTML()
            c.images = {'cover.png': '000000.png', 'map.png': '000001.png'}
            page = Mock()
            page.abshref.side_effect = lambda href: href
            root = etree.Element(XHTML('body'))
            img = etree.SubElement(root, XHTML('img'), srcset='images/000000.png 1x, map.png 2x')
            other = etree.SubElement(root, XHTML('img'), src='cover.png', srcset='map.png 2x')
            empty = etree.SubElement(root, XHTML('img'), src='')
            c.set_missing_image_sources(root, page)
            self.assertEqual(img.get('src'), 'map.png')
            self.assertEqual(other.get('src'), 'cover.png')
            self.assertIsNone(empty.get('src'))

            c.images = {'small.png': '000000.png', 'big.png': '000001.png'}
            for srcset in ('small.png 100w, big.png 800w', 'big.png 2x, small.png', 'small.png .5x, big.png'):
                root = etree.Element(XHTML('body'))
                img = etree.SubElement(root, XHTML('img'), srcset=srcset)
                c.set_missing_image_sources(root, page)
                self.assertEqual(img.get('src'), 'big.png', srcset)

        def test_inline_style_urls(self) -> None:
            c = OEB2HTMLInlineCSSizer()
            c.images = {'OEBPS/img/art.png': '000000.png'}
            c.fonts = {'fonts/f.ttf': '000000.ttf'}
            self.assertEqual(c.rewrite_style_urls('display: block'), 'display: block')
            self.assertEqual(
                c.rewrite_style_urls('background-image: url(OEBPS/img/art.png); display: block'),
                'background-image: url(images/000000.png); display: block',
            )
            self.assertEqual(c.rewrite_style_urls('src: url(fonts/f.ttf)'), 'src: url(fonts/000000.ttf)')
            self.assertEqual(c.rewrite_style_urls('background-image: url(missing.png)'), 'background-image: url(missing.png)')

        def test_no_css_hidden_element_tail(self) -> None:
            from typing import cast

            from lxml import etree

            root = etree.fromstring(
                f'<p xmlns="{XHTML_NS}">Please <span style="display:none">HIDDEN</span>do <span style="visibility:hidden">X</span>not &amp; leave.</p>'
            )

            class FakeStylizer:
                def style(self, elem: _Element) -> dict[str, str]:
                    ans = dict.fromkeys(('display', 'visibility', 'font-weight', 'font-style', 'text-decoration'), '')
                    for decl in elem.get('style', '').split(';'):
                        if decl:
                            k, v = decl.split(':')
                            ans[k] = v
                    return ans

            text = ''.join(OEB2HTMLNoCSSizer().dump_text(root, cast('Stylizer', FakeStylizer()), cast('Manifest.Item', None)))
            self.assertEqual(text, '<p>Please do not &amp; leave.</p>')

        def test_text_after_comment(self) -> None:
            from typing import cast

            from lxml import etree

            root = etree.fromstring(f'<p xmlns="{XHTML_NS}">a<!-- c --> 1 &lt; 2 &amp; b</p>')
            for cls in (OEB2HTMLNoCSSizer, OEB2HTMLInlineCSSizer, OEB2HTMLClassCSSizer):
                with self.subTest(cls=cls.__name__):
                    text = cls().dump_text(root[0], cast('Stylizer', None), cast('Manifest.Item', None))
                    self.assertEqual(''.join(text), ' 1 &lt; 2 &amp; b')

        def test_literal_entity_text(self) -> None:
            from pathlib import Path
            from tempfile import TemporaryDirectory

            from calibre.ebooks.conversion.plumber import Plumber
            from calibre.utils.logging import DevNull
            from calibre.utils.zipfile import ZipFile

            with TemporaryDirectory() as tdir:
                src, dest = Path(tdir) / 'input.html', Path(tdir) / 'output.htmlz'
                src.write_text(
                    '<html><head><title>&amp;copy;</title></head><body><p title="&amp;amp;" style="font-family: \'a&amp;amp;&lt;b\'">'
                    '&amp;lt;b&amp;gt; &amp;#60; &lt; "</p></body></html>',
                    encoding='utf-8',
                )
                for css_type in ('class', 'tag', 'inline'):
                    with self.subTest(css_type=css_type):
                        plumber = Plumber(str(src), str(dest), DevNull())
                        plumber.merge_ui_recommendations([('htmlz_css_type', css_type, 3)])
                        plumber.run()
                        with ZipFile(str(dest)) as zf:
                            html = zf.read('index.html').decode('utf-8')
                        self.assertIn('<title>&amp;copy;</title>', html)
                        self.assertIn('title="&amp;amp;"', html)
                        self.assertIn('&amp;lt;b&amp;gt; &amp;#60; &lt; "', html)
                        if css_type == 'inline':
                            self.assertIn('a&amp;amp;&lt;b', html)

    return unittest.defaultTestLoader.loadTestsFromTestCase(OEB2HTMLTest)
