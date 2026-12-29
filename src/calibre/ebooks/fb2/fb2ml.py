# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Transform OEB content into FB2 markup
"""

import re
import textwrap
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, cast
from urllib.parse import quote, unquote, urldefrag, urlparse
from xml.sax.saxutils import escape

from lxml import etree

from calibre.constants import __appname__, __version__
from calibre.ebooks.oeb.base import urlnormalize
from calibre.ebooks.oeb.lists import LIST_TAGS, OpenList, bullet_marker, number_marker
from calibre.utils.img import save_cover_data_to
from calibre.utils.localization import lang_as_iso639_1
from calibre.utils.xml_parse import prepare_for_parsing, safe_xml_fromstring
from polyglot.binary import as_base64_unicode

if TYPE_CHECKING:
    import unittest
    from collections.abc import Iterable
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import TOC, Manifest, OEBBook
    from calibre.ebooks.oeb.stylizer import Style, Stylizer
    from calibre.utils.logging import Log


def xhtml_tag(elem: _Element) -> str:
    """
    The name of the tag of elem without the namespace, empty if it is not an
    XHTML element
    """
    from calibre.ebooks.oeb.base import XHTML_NS, barename, namespace

    tag = elem.tag
    return barename(tag) if isinstance(tag, str) and namespace(tag) == XHTML_NS else ''


BLOCK_DISPLAYS = frozenset({'block', 'flex', 'flow-root', 'grid', 'list-item', 'table', 'table-caption', 'table-row', 'table-cell'})
# Elements that stay in the text around them when they are floated, as drop caps are
FLOATABLE_INLINE_TAGS = frozenset({'a', 'b', 'big', 'em', 'font', 'i', 'img', 'small', 'span', 'strong'})

# Put around the markers of list items until clean_text(), cannot be present in XML
MARKER_START, MARKER_END = '\x01', '\x02'


def list_marker(style: Style, number: int) -> str:
    name = str(style['list-style-type'])
    bullet = bullet_marker(name)
    return number_marker(name, number) if bullet is None else bullet


def quote_url(url: str) -> str:
    """
    Quote only the ASCII characters that are not allowed in a URL. urlnormalize() would also
    quote the reserved characters in the host and query, and quoting non-ASCII characters
    breaks international domain names in some readers.
    """
    url = re.sub(r'%(?![0-9a-fA-F]{2})', '%25', url.replace('\\', '/'))
    return re.sub(r'[\x00-\x20"<>\\^`{|}\x7f]+', lambda m: quote(m.group()), url)


class FB2MLizer:
    """
    Todo: * Include more FB2 specific tags in the conversion.
          * Handle notes and anchor links.
    """

    def __init__(self, log: Log) -> None:
        self.log = log
        self.reset_state()

    def reset_state(self) -> None:
        # Used to ensure text and tags are always within <p> and </p>
        self.in_p = False
        # Set at the end of a block element in an open paragraph or table cell,
        # the content after it is separated from it
        self.block_ended = False
        # Mapping of image names. OEB allows for images to have the same name but be stored
        # in different directories. FB2 images are all in a flat layout so we rename all images
        # into a sequential numbering system to ensure there are no collisions between image names.
        self.image_hrefs: dict[str, str] = {}
        # Mapping of toc items and their
        # Maps href to {None: 'page'} or {id: level}, set to None once the page section has been started
        self.toc: dict[str, dict[str | None, int | str] | None] = {}
        # Used to see whether a new <section> needs to be opened
        self.section_level = 0
        # Set when a <section> was started for a <body> the TOC points to, the
        # first element with text in it is used as the <title>
        self.pending_title = False
        # Greater than zero while converting the contents of a table cell, which
        # can only have inline content
        self.in_table_cell = 0
        # Maps the targets of internal links, href#id or href for the start of
        # a file, to the FB2 id of the element they are converted to
        self.link_targets: dict[str, str] = {}
        # Anchors for the start of a file, output with its first content, so
        # that they are in the section of its first content
        self.pending_anchors: list[str] = []
        # The start tag of the open link, to reopen it after closing it
        self.link_start_tag = '<a>'
        # The lists that are being converted, the innermost one is last
        self.open_lists: list[OpenList] = []
        # The marker of a list item that is yet to be output, before the first
        # content of the item
        self.pending_marker = ''

    def extract_content(self, oeb_book: OEBBook, opts: Values) -> str:
        self.log.info('Converting XHTML to FB2 markup...')
        self.oeb_book = oeb_book
        self.opts = opts
        self.reset_state()

        # Used for adding <section>s and <title>s to allow readers
        # to generate toc from the document.
        if self.opts.sectionize == 'toc':
            self.create_flat_toc(self.oeb_book.toc, 1)
        self.collect_link_targets()

        return self.fb2mlize_spine()

    def link_target(self, page: Manifest.Item, href: str) -> str | None:
        """
        The target of the link with href in page, as href#id or href for the
        start of a file, or None if the link is not to a file in the spine
        """
        purl = urlparse(href)
        if purl.scheme or purl.netloc:
            return None
        path, frag = urldefrag(urlnormalize(page.abshref(href)))
        if path not in self.spine_hrefs:
            return None
        return f'{path}#{unquote(frag)}' if frag else path

    def collect_link_targets(self) -> None:
        from calibre.ebooks.oeb.base import XHTML

        self.spine_hrefs = {item.href for item in self.oeb_book.spine}
        for item in self.oeb_book.spine:
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            for a in root.iter(XHTML('a')):
                href = a.get('href')
                if href and (target := self.link_target(item, href)) is not None and target not in self.link_targets:
                    self.link_targets[target] = f'link{len(self.link_targets)}'

    def link_anchors(self, elem: _Element, tag: str, page: Manifest.Item) -> list[str]:
        """
        Processing instructions marking the position of the targets of
        internal links at elem, converted to ids by resolve_links()
        """
        if not self.link_targets:
            return []
        targets = []
        if tag == 'body':
            targets.append(page.href)
        for attr in ('id', 'name') if tag == 'a' else ('id',):
            if val := elem.get(attr):
                targets.append(f'{page.href}#{val}')
        ans = [f'<?fb2-anchor {fb2_id}?>' for t in targets if (fb2_id := self.link_targets.get(t))]
        if tag == 'body':
            self.pending_anchors += ans
            return []
        return ans

    def start_tag(self, tag: str) -> str:
        return self.link_start_tag if tag == 'a' else f'<{tag}>'

    def resolve_links(self, root: _Element) -> None:
        """
        Give the elements at the anchors of link targets their ids and remove
        links whose target is not in the output
        """
        fb2 = '{http://www.gribuser.ru/xml/fictionbook/2.0}'
        href_attr = '{http://www.w3.org/1999/xlink}href'
        can_have_id = {fb2 + x for x in ('p', 'section', 'table')}
        containers = {fb2 + x for x in ('body', 'section', 'title')}
        ids: dict[str, str] = {}

        def remove_preserving_tail(e: _Element) -> None:
            parent = e.getparent()
            assert parent is not None
            if e.tail:
                prev = e.getprevious()
                if prev is not None:
                    prev.tail = (prev.tail or '') + e.tail
                else:
                    parent.text = (parent.text or '') + e.tail
            parent.remove(e)

        for pi in cast('list[_Element]', root.xpath('//processing-instruction("fb2-anchor")')):
            fb2_id = (pi.text or '').strip()
            # The paragraph or table the anchor is in, otherwise the next
            # block, otherwise the section it is in
            parent = pi.getparent()
            target = None
            if parent is not None and parent.tag in containers:
                target = next((x for x in pi.itersiblings() if x.tag in can_have_id), None)
            if target is None:
                target = next((x for x in pi.iterancestors() if x.tag in can_have_id), None)
            remove_preserving_tail(pi)
            if target is not None and fb2_id not in ids:
                # Use the next block instead of an empty paragraph
                nxt = target.getnext()
                if target.tag == fb2 + 'p' and not target.text and not len(target) and nxt is not None and nxt.tag in can_have_id:
                    if not target.get('id') and not nxt.get('id'):
                        remove_preserving_tail(target)
                    target = nxt
                ids[fb2_id] = target.get('id') or fb2_id
                target.set('id', ids[fb2_id])

        for a in tuple(root.iter(fb2 + 'a')):
            href = a.get(href_attr) or ''
            if not href.startswith('#link'):
                continue
            if fb2_id := ids.get(href[1:]):
                a.set(href_attr, '#' + fb2_id)
                continue
            # The target is not in the output, keep only the text of the link
            parent = a.getparent()
            assert parent is not None
            prev = a.getprevious()
            if a.text:
                if prev is not None:
                    prev.tail = (prev.tail or '') + a.text
                else:
                    parent.text = (parent.text or '') + a.text
            idx = parent.index(a)
            for i, child in enumerate(tuple(a)):
                parent.insert(idx + i, child)
            remove_preserving_tail(a)

    def fb2mlize_spine(self) -> str:
        output = (
            self.fb2_header(),
            self.get_text(),
            self.fb2mlize_images(),
            self.fb2_footer(),
        )
        output = self.clean_text('\n'.join(output))

        if self.link_targets or self.opts.pretty_print:
            # The images are larger than the default limit for text, so huge_tree is needed. Parse UTF-8 bytes, not a string, as
            # some libxml2 builds fail with an internal error on long strings containing characters outside the BMP, such as emoji,
            # see https://bugs.launchpad.net/lxml/+bug/2125756
            raw, encoding = prepare_for_parsing(output)
            root = etree.fromstring(raw, parser=etree.XMLParser(huge_tree=True, recover=True, no_network=True, resolve_entities=False, encoding=encoding))
            if self.link_targets:
                self.resolve_links(root)
            output = etree.tostring(root, encoding='unicode', pretty_print=bool(self.opts.pretty_print))

        return '<?xml version="1.0" encoding="UTF-8"?>\n' + output

    def clean_text(self, text: str) -> str:
        # The markers of list items are output just before their first content,
        # move them before the tags that were opened for that content
        opening_tag = r'<(?:strong|emphasis|strikethrough|sub|sup)>|<a(?: [^>]*)?>|<\?fb2-anchor [^>]*>'
        text = re.sub(rf'((?:(?:{opening_tag})\s*)+)({MARKER_START}[^{MARKER_END}]*{MARKER_END})', r'\2\1', text)
        text = re.sub(rf'{MARKER_START}([^{MARKER_END}]*){MARKER_END}\s*', r'\1 ', text)

        # Remove pointless tags, but keep any whitespace and link targets in
        # them. Removing a tag can leave the tag around it empty. Links around
        # blocks are closed and reopened, which leaves them empty.
        empty_tag = r'<(strong|emphasis|strikethrough|sub|sup|a)(?: [^>]*)?>((?:\s|<\?fb2-anchor [^>]*>)*)</\1>'
        count = 1
        while count:
            text, count = re.subn(empty_tag, r'\2', text)

        # Clean up paragraphs endings.
        text = re.sub(r'(?ma)\s+</p>', '</p>', text)
        # Condense empty paragraphs into a line break.
        text = re.sub(r'(?mu)(?:<p></p>\s*){3,}', '<empty-line/>', text)
        # Remove empty paragraphs.
        text = re.sub(r'(?mu)<p></p>\s*', '', text)
        # Put the paragraph following a paragraph on a separate line.
        text = re.sub(r'(?mu)</p>\s*<p>', '</p>\n<p>', text)

        if self.opts.insert_blank_line:
            text = re.sub(r'(?mu)</p>', '</p><empty-line/>', text)

        # Clean up title endings.
        text = re.sub(r'(?mu)\s+</title>', '</title>', text)
        # Remove empty title elements.
        text = re.sub(r'(?mu)<title></title>\s*', '', text)
        # Put the paragraph following a title on a separate line.
        text = re.sub(r'(?mu)</title>\s*<p>', '</title>\n<p>', text)

        # Put tables on separate lines.
        text = re.sub(r'(?mu)\s*<table>', '\n<table>', text)
        text = re.sub(r'(?mu)</table>\s*', '</table>\n', text)

        # Put line breaks between paragraphs on a separate line.
        text = re.sub(r'(?mu)</(p|title)>\s*<empty-line/>', r'</\1>\n<empty-line/>', text)
        text = re.sub(r'(?mu)<empty-line/>\s*<p>', '<empty-line/>\n<p>', text)

        # Remove empty sections.
        text = re.sub(r'(?mu)<section>\s*</section>', '', text)
        # Clean up sections starts and ends.
        text = re.sub(r'(?mu)\s*<section>', '\n<section>', text)
        text = re.sub(r'(?mu)<section>\s*', '<section>\n', text)
        text = re.sub(r'(?mu)\s*</section>', '\n</section>', text)
        text = re.sub(r'(?mu)</section>\s*', '</section>\n', text)

        return text

    def fb2_header(self) -> str:
        from calibre.ebooks.oeb.base import OPF

        metadata = {}
        metadata['title'] = self.oeb_book.metadata.title[0].value
        metadata['appname'] = __appname__
        metadata['version'] = __version__
        metadata['date'] = f'{datetime.now().day}.{datetime.now().month}.{datetime.now().year}'  # ruff: ignore[call-datetime-now-without-tzinfo]
        if self.oeb_book.metadata.language:
            lc = lang_as_iso639_1(self.oeb_book.metadata.language[0].value)
            if not lc:
                lc = self.oeb_book.metadata.language[0].value
            metadata['lang'] = lc or 'en'
        else:
            metadata['lang'] = 'en'
        metadata['id'] = None
        metadata['cover'] = self.get_cover()
        metadata['genre'] = self.opts.fb2_genre

        metadata['author'] = ''
        for auth in self.oeb_book.metadata.creator:
            author_first = ''
            author_middle = ''
            author_last = ''
            author_parts = auth.value.split(' ')
            if len(author_parts) == 1:
                author_last = author_parts[0]
            elif len(author_parts) == 2:
                author_first = author_parts[0]
                author_last = author_parts[1]
            else:
                author_first = author_parts[0]
                author_middle = ' '.join(author_parts[1:-1])
                author_last = author_parts[-1]
            metadata['author'] += '<author>'
            metadata['author'] += f'<first-name>{escape(author_first)}</first-name>'
            if author_middle:
                metadata['author'] += f'<middle-name>{escape(author_middle)}</middle-name>'
            metadata['author'] += f'<last-name>{escape(author_last)}</last-name>'
            metadata['author'] += '</author>'
        if not metadata['author']:
            metadata['author'] = '<author><first-name></first-name><last-name></last-name></author>'

        metadata['keywords'] = ''
        tags = list(map(str, self.oeb_book.metadata.subject))
        if tags:
            tags = ', '.join(escape(x) for x in tags)
            metadata['keywords'] = f'<keywords>{tags}</keywords>'

        metadata['sequence'] = ''
        if self.oeb_book.metadata.series:
            index = '1'
            if self.oeb_book.metadata.series_index:
                index = self.oeb_book.metadata.series_index[0]
            metadata['sequence'] = '<sequence name="{}" number="{}"/>'.format(escape(f'{self.oeb_book.metadata.series[0]}', {'"': '&quot;'}), index)

        year = publisher = isbn = ''
        identifiers = self.oeb_book.metadata['identifier']
        for x in identifiers:
            if (x.get(OPF('scheme')) or '').lower() == 'uuid' or str(x).startswith('urn:uuid:'):
                metadata['id'] = str(x).split(':')[-1]
                break
        if metadata['id'] is None:
            self.log.warn('No UUID identifier found')
            metadata['id'] = str(uuid.uuid4())

        try:
            date = self.oeb_book.metadata['date'][0]
        except IndexError:
            pass
        else:
            year = '<year>{}</year>'.format(escape(date.value.partition('-')[0]))

        try:
            publisher = self.oeb_book.metadata['publisher'][0]
        except IndexError:
            pass
        else:
            publisher = f'<publisher>{escape(publisher.value)}</publisher>'

        for x in identifiers:
            if (x.get(OPF('scheme')) or '').lower() == 'isbn':
                isbn = f'<isbn>{escape(x.value)}</isbn>'

        metadata['year'], metadata['isbn'], metadata['publisher'] = year, isbn, publisher
        for key, value in metadata.items():
            if key not in ('author', 'cover', 'sequence', 'keywords', 'year', 'publisher', 'isbn'):
                metadata[key] = escape(cast('str', value))

        try:
            comments = self.oeb_book.metadata['description'][0]
        except Exception:
            metadata['comments'] = ''
        else:
            from calibre.utils.html2text import html2text

            metadata['comments'] = f'<annotation><p>{escape(html2text(comments.value).strip())}</p></annotation>'

        # Keep the indentation level of the description the same as the body.
        header = (
            textwrap.dedent('''\
            <FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0" xmlns:l="http://www.w3.org/1999/xlink">
            <description>
                <title-info>
                    <genre>%(genre)s</genre>
                    %(author)s
                    <book-title>%(title)s</book-title>
                    %(cover)s
                    <lang>%(lang)s</lang>
                    %(keywords)s
                    %(sequence)s
                    %(comments)s
                </title-info>
                <document-info>
                    %(author)s
                    <program-used>%(appname)s %(version)s</program-used>
                    <date>%(date)s</date>
                    <id>%(id)s</id>
                    <version>1.0</version>
                </document-info>
                <publish-info>
                    %(publisher)s
                    %(year)s
                    %(isbn)s
                </publish-info>
            </description>''')
            % metadata
        )

        # Remove empty lines.
        return '\n'.join(filter(str.strip, header.splitlines()))

    def fb2_footer(self) -> str:
        return '</FictionBook>'

    def get_cover(self) -> str:
        from calibre.ebooks.oeb.base import OEB_RASTER_IMAGES, is_element_list, xpath

        cover_href = None

        # Get the raster cover if it's available.
        if self.oeb_book.metadata.cover and str(self.oeb_book.metadata.cover[0]) in self.oeb_book.manifest.ids:
            id = str(self.oeb_book.metadata.cover[0])
            cover_item = self.oeb_book.manifest.ids[id]
            if cover_item.media_type in OEB_RASTER_IMAGES:
                cover_href = cover_item.href
        else:
            # Figure out if we have a title page or a cover page
            page_name = ''
            if 'titlepage' in self.oeb_book.guide:
                page_name = 'titlepage'
            elif 'cover' in self.oeb_book.guide:
                page_name = 'cover'

            if page_name:
                cover_item = self.oeb_book.manifest.hrefs[self.oeb_book.guide[page_name].href]
                root = cover_item.data
                if isinstance(root, etree._Element):  # the guide can also point directly to an image
                    # Get the first image in the page
                    imgs = xpath(root, '//h:img[@src]')
                    assert is_element_list(imgs)
                    for img in imgs:
                        cover_href = cover_item.abshref(urlnormalize(img.attrib['src']))
                        break

        # Only write the image tag if it is in the manifest.
        if cover_href and cover_href in self.oeb_book.manifest.hrefs:
            if cover_href not in self.image_hrefs:
                self.image_hrefs[cover_href] = f'img_{len(self.image_hrefs)}'
            return f'<coverpage><image l:href="#{self.image_hrefs[cover_href]}"/></coverpage>'

        return ''

    def get_text(self) -> str:
        from calibre.ebooks.oeb.base import XHTML
        from calibre.ebooks.oeb.stylizer import Stylizer

        text = ['<body>']

        # Create main section if there are no others to create
        if self.opts.sectionize == 'nothing':
            text.append('<section>')
            self.section_level += 1

        for item in self.oeb_book.spine:
            self.log.debug(f'Converting {item.href} to FictionBook2 XML')
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            stylizer = Stylizer(root, item.href, self.oeb_book, self.opts, self.opts.output_profile)

            # Start a <section> if we must sectionize each file or if the TOC references this page
            page_section_open = False
            if self.opts.sectionize == 'files' or None in (self.toc.get(item.href) or ()):
                text.append('<section>')
                page_section_open = True
                self.section_level += 1

            body = root.find(XHTML('body'))
            assert body is not None
            # Comments must not split the text around them into separate paragraphs
            etree.strip_elements(body, etree.Comment, with_tail=False)
            text += self.dump_text(body, stylizer, item)
            self.pending_title = False

            if page_section_open:
                text.append('</section>')
                self.section_level -= 1

        # Close any open sections
        while self.section_level > 0:
            text.append('</section>')
            self.section_level -= 1

        text.append('</body>')
        return ''.join(text)

    def fb2mlize_images(self) -> str:
        """
        This function uses the self.image_hrefs dictionary mapping. It is populated by the dump_text function.
        """
        from calibre.ebooks.oeb.base import OEB_RASTER_IMAGES

        images = []
        for item in self.oeb_book.manifest:
            # Don't write the image if it's not referenced in the document's text.
            if item.href not in self.image_hrefs:
                continue
            if item.media_type in OEB_RASTER_IMAGES:
                try:
                    if item.media_type not in ('image/jpeg', 'image/png'):
                        idata = item.data
                        assert isinstance(idata, bytes)  # raster images are unparsed bytes, errors are logged below
                        imdata = save_cover_data_to(idata, compression_quality=70)
                        raw_data = as_base64_unicode(imdata)
                        content_type = 'image/jpeg'
                    else:
                        raw_data = as_base64_unicode(item.data)
                        content_type = item.media_type
                    # Don't put the encoded image on a single line.
                    step = 72
                    data = '\n'.join(raw_data[i : i + step] for i in range(0, len(raw_data), step))
                    images.append(f'<binary id="{self.image_hrefs[item.href]}" content-type="{content_type}">{data}</binary>')
                except Exception as e:
                    self.log.error(f'Error: Could not include file {item.href} because {e}.')
        return '\n'.join(images)

    def create_flat_toc(self, nodes: Iterable[TOC], level: int) -> None:
        for item in nodes:
            if item.href is None:
                self.create_flat_toc(item.nodes, level + 1)
                continue
            href, mid, id = item.href.partition('#')
            entry = self.toc.get(href, None)
            if not entry:
                entry = self.toc[href] = {}
            if not id:
                entry[None] = 'page'
            else:
                entry[id] = level
            self.create_flat_toc(item.nodes, level + 1)

    def ensure_p(self) -> tuple[list[str], list[str]]:
        if self.in_p or self.in_table_cell:
            return [], []
        else:
            self.in_p = True
            return ['<p>'], ['p']

    def text_in_p(self, text: str) -> list[str]:
        """
        Escape text, putting it in a paragraph of its own if no paragraph is
        open. Table cells cannot have paragraphs.
        """
        escaped = escape(text)
        if self.in_p or self.in_table_cell:
            return [escaped]
        return ['<p>', escaped, '</p>']

    def start_inline_content(self, tags: list[str]) -> tuple[list[str], list[str]]:
        """
        Must be called before inline content. Starts a paragraph if there is none
        or if the content comes after a block element in the open paragraph.
        """
        if self.block_ended:
            return self.close_open_p(tags)[0], []
        return self.ensure_p()

    def take_marker(self) -> list[str]:
        marker, self.pending_marker = self.pending_marker, ''
        return [marker] if marker else []

    def flush_marker(self) -> list[str]:
        """
        Output the pending marker, when there is no content of its item for it
        to go before, in a paragraph of its own if no paragraph is open
        """
        marker = self.take_marker()
        if marker and not (self.in_p or self.in_table_cell):
            return ['<p>', *marker, '</p>']
        return marker

    def is_skipped(self, elem: _Element, stylizer: Stylizer) -> bool:
        if not xhtml_tag(elem):
            return True
        style = stylizer.style(elem)
        return style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden'

    def is_block(self, elem: _Element, stylizer: Stylizer) -> bool:
        tag = xhtml_tag(elem)
        if tag in ('div', 'li', 'p', 'hr'):
            return True
        if tag == 'br':
            return False
        style = stylizer.style(elem)
        if tag in FLOATABLE_INLINE_TAGS and style['float'] in ('left', 'right'):
            return False
        return style['display'] in BLOCK_DISPLAYS

    def starts_section(self, elem: _Element, page: Manifest.Item, tag_stack: list[str]) -> bool:
        """
        Whether a <section> or its <title> could start in elem, which is
        possible only outside paragraphs
        """
        if self.opts.sectionize != 'toc' or tag_stack:
            return False
        toc_entry = self.toc.get(page.href) or {}
        return self.pending_title or None in toc_entry or any(x.get('id') in toc_entry for x in elem.iter(etree.Element))

    def close_open_p(self, tags: list[str]) -> tuple[list[str], bool]:
        text = ['']
        added_p = False
        self.block_ended = False

        if self.in_table_cell:
            # Table cells cannot have paragraphs, separate blocks with a space
            text.append(' ')
        elif self.in_p:
            # Close all up to p. Close p. Reopen all closed tags including p.
            closed_tags = []
            tags.reverse()
            for t in tags:
                text.append(f'</{t}>')
                closed_tags.append(t)
                if t == 'p':
                    break
            closed_tags.reverse()
            for t in closed_tags:
                text.append(self.start_tag(t))
        else:
            text.append('<p>')
            added_p = True
            self.in_p = True

        return text, added_p

    def handle_simple_tag(self, tag: str, tags: list[str]) -> tuple[list[str], list[str]]:
        s_out: list[str] = []
        s_tags: list[str] = []
        if tag not in tags:
            p_out, p_tags = self.ensure_p()
            s_out += p_out
            s_tags += p_tags
            s_out.append(f'<{tag}>')
            s_tags.append(tag)
        return s_out, s_tags

    def table_rows(self, table: _Element, stylizer: Stylizer, page: Manifest.Item) -> list[list[_Element]]:
        """
        Return the cells of each row of the table that has cells, or nothing
        if the table cannot be converted to an FB2 table without losing
        content or structure: when it has content outside its cells or, as
        tables used for layout do, headings or Table of Contents targets.
        """
        hidden = ('none', 'oeb-page-head', 'oeb-page-foot')

        def is_hidden(elem: _Element) -> bool:
            style = stylizer.style(elem)
            return style['display'] in hidden or style['visibility'] == 'hidden'

        def display(elem: _Element) -> str:
            return {'tr': 'table-row', 'td': 'table-cell', 'th': 'table-cell'}.get(xhtml_tag(elem)) or str(stylizer.style(elem)['display'])

        def blank(text: str | None) -> bool:
            return not text or not text.strip()

        rows: list[list[_Element]] = []

        def add_row(row: _Element) -> bool:
            if not blank(row.text):
                return False
            cells = []
            for child in row:
                if not blank(child.tail):
                    return False
                if not xhtml_tag(child) or is_hidden(child):
                    continue
                if display(child) != 'table-cell':
                    return False
                cells.append(child)
            if cells:
                rows.append(cells)
            return True

        def add_rows(parent: _Element) -> bool:
            if not blank(parent.text):
                return False
            for child in parent:
                if not blank(child.tail):
                    return False
                tag = xhtml_tag(child)
                if not tag or is_hidden(child):
                    continue
                d = display(child)
                if d == 'table-row':
                    if not add_row(child):
                        return False
                elif d in ('table-header-group', 'table-row-group', 'table-footer-group') or tag in ('thead', 'tbody', 'tfoot'):
                    if parent is not table or not add_rows(child):
                        return False
                elif parent is not table or not (tag in ('caption', 'colgroup', 'col') or d in ('table-caption', 'table-column-group', 'table-column')):
                    return False
            return True

        if not add_rows(table):
            return []
        toc_entry = self.toc.get(page.href) if self.opts.sectionize == 'toc' else None
        for elem in table.iterdescendants():
            if xhtml_tag(elem) in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6') or (toc_entry and elem.get('id') in toc_entry):
                return []
        return rows

    def dump_table(
        self, table: _Element, rows: list[list[_Element]], stylizer: Stylizer, page: Manifest.Item, tag_stack: list[str], anchors: list[str]
    ) -> list[str]:
        """
        Convert the table to an FB2 table. Tables cannot be in paragraphs, so
        the open paragraph is closed before it and reopened after it.
        """
        fb2_out: list[str] = []
        closed_tags: list[str] = []
        if self.in_p:
            for t in reversed(tag_stack):
                fb2_out.append(f'</{t}>')
                closed_tags.append(t)
                if t == 'p':
                    break
            self.in_p = False
        closed_tags.reverse()
        fb2_out += self.pending_anchors + anchors
        self.pending_anchors = []
        # The caption is a paragraph before the table
        for child in table:
            if xhtml_tag(child) and (xhtml_tag(child) == 'caption' or stylizer.style(child)['display'] == 'table-caption'):
                fb2_out.append('<p>')
                self.in_p = True
                fb2_out += self.dump_text(child, stylizer, page, ['p'])
                fb2_out += self.close_tags(['p'])
        fb2_out.append('<table>')
        for cells in rows:
            fb2_out.append('<tr>')
            for cell in cells:
                name = 'th' if xhtml_tag(cell) == 'th' else 'td'
                attrs = ''
                for attr in ('colspan', 'rowspan'):
                    try:
                        span = int(cell.get(attr, 1))
                    except ValueError:
                        continue
                    if span > 1:
                        attrs += f' {attr}="{span}"'
                fb2_out.append(f'<{name}{attrs}>')
                self.in_table_cell += 1
                try:
                    cell_out = self.dump_text(cell, stylizer, page, [name])
                finally:
                    self.in_table_cell -= 1
                    self.block_ended = False
                while cell_out and not cell_out[0].strip():
                    del cell_out[0]
                fb2_out += cell_out
                fb2_out.append(f'</{name}>')
            fb2_out.append('</tr>')
        fb2_out.append('</table>')
        if closed_tags:
            fb2_out += [self.start_tag(t) for t in closed_tags]
            self.in_p = True
        return fb2_out

    def dump_text(self, elem_tree: _Element, stylizer: Stylizer, page: Manifest.Item, tag_stack: list[str] | None = None) -> list[str]:
        """
        This function is intended to be used in a recursive manner. dump_text will
        run though all elements in the elem_tree and call itself on each element.

        self.image_hrefs will be populated by calling this function.

        @param elem_tree: etree representation of XHTML content to be transformed.
        @param stylizer: Used to track the style of elements within the tree.
        @param page: OEB page used to determine absolute urls.
        @param tag_stack: List of open FB2 tags to take into account.

        @return: List of string representing the XHTML converted to FB2 markup.
        """
        if tag_stack is None:
            tag_stack = []

        if self.is_skipped(elem_tree, stylizer):
            return []
        style = stylizer.style(elem_tree)

        # FB2 generated output.
        fb2_out: list[str] = []
        # FB2 tags in the order they are opened. This will be used to close the tags.
        tags: list[str] = []
        # First tag in tree
        tag = xhtml_tag(elem_tree)
        anchors = self.link_anchors(elem_tree, tag, page)
        # Number of blank lines above tag
        try:
            ems = round((float(style.marginTop) / style.fontSize) - 1)
            ems = max(ems, 0)
        except Exception:
            ems = 0

        # Convert TOC entries to <title>s and add <section>s
        if self.opts.sectionize == 'toc':
            # A section cannot be a child of any other element than another section,
            # so leave the tag alone if there are parents
            if not tag_stack:
                # There are two reasons to start a new section here: the TOC pointed to
                # this page (then we use the first non-<body> on the page as a <title>), or
                # the TOC pointed to a specific element
                newlevel = 0
                start_title = False
                toc_entry = self.toc.get(page.href, None)
                if toc_entry is not None:
                    if None in toc_entry:
                        if tag != 'body' and hasattr(elem_tree, 'text') and elem_tree.text:
                            newlevel = 1
                            del toc_entry[None]
                    if not newlevel and elem_tree.attrib.get('id', None) is not None:
                        # only the None key maps to a str
                        newlevel = cast('int | None', toc_entry.get(elem_tree.attrib.get('id', None), None))
                if self.pending_title and tag != 'body' and hasattr(elem_tree, 'text') and elem_tree.text:
                    self.pending_title = False
                    start_title = True

                # Start a new section if necessary
                if newlevel:
                    while newlevel <= self.section_level:
                        fb2_out.append('</section>')
                        self.section_level -= 1
                    fb2_out.append('<section>')
                    self.section_level += 1
                    if tag == 'body':
                        # The whole page would be the title, use its first
                        # element with text instead
                        self.pending_title = True
                    else:
                        self.pending_title = False
                        start_title = True
                if start_title:
                    fb2_out.append('<title>')
                    tags.append('title')
            if self.section_level == 0:
                # If none of the prior processing made a section, make one now to be FB2 spec compliant
                fb2_out.append('<section>')
                self.section_level += 1

        if (
            (tag == 'table' or style['display'] == 'table')
            and not self.in_table_cell
            and 'title' not in tag_stack + tags
            # The first element with text is to be used as the section title
            and not self.pending_title
            and not (self.opts.sectionize == 'toc' and None in (self.toc.get(page.href) or ()))
        ):
            rows = self.table_rows(elem_tree, stylizer, page)
            if rows:
                # The marker cannot be in the table
                fb2_out += self.flush_marker()
                fb2_out += self.dump_table(elem_tree, rows, stylizer, page, tag_stack + tags, anchors)
                tags.reverse()
                fb2_out += self.close_tags(tags)
                return fb2_out

        # Process the XHTML tag and styles. Converted to an FB2 tag.
        # Use individual if statement not if else. There can be
        # only one XHTML tag but it can have multiple styles.
        if tag == 'img' and elem_tree.attrib.get('src', None):
            # Only write the image tag if it is in the manifest.
            ihref = urlnormalize(page.abshref(elem_tree.attrib['src']))
            if ihref in self.oeb_book.manifest.hrefs:
                if ihref not in self.image_hrefs:
                    self.image_hrefs[ihref] = f'img_{len(self.image_hrefs)}'
                p_txt, p_tag = self.ensure_p()
                fb2_out += p_txt
                tags += p_tag
                fb2_out += self.take_marker()
                fb2_out.append(f'<image l:href="#{self.image_hrefs[ihref]}"/>')
            else:
                self.log.warn(f'Ignoring image not in manifest: {ihref}')
        if self.in_table_cell:
            if tag in ('br', 'hr'):
                fb2_out.append(' ')
        elif tag in ('br', 'hr') or ems >= 1:
            if ems < 1:
                multiplier = 1
            else:
                multiplier = ems
            if self.in_p:
                closed_tags = []
                open_tags = tag_stack + tags
                open_tags.reverse()
                for t in open_tags:
                    fb2_out.append(f'</{t}>')
                    closed_tags.append(t)
                    if t == 'p':
                        break
                fb2_out.append('<empty-line/>' * multiplier)
                closed_tags.reverse()
                for t in closed_tags:
                    fb2_out.append(self.start_tag(t))
            else:
                fb2_out.append('<empty-line/>' * multiplier)
            self.block_ended = False
        is_block = tag != 'hr' and self.is_block(elem_tree, stylizer)
        marker = ''
        if tag == 'li' and self.open_lists and style['display'] == 'list-item':
            marker = list_marker(style, self.open_lists[-1].number_item(elem_tree))
            if marker:
                # An outer item can have no content before this one
                fb2_out += self.flush_marker()
        if tag in ('div', 'li', 'p') or (is_block and self.in_p):
            p_text, added_p = self.close_open_p(tag_stack + tags)
            fb2_out += p_text
            if added_p:
                tags.append('p')
        elif self.in_table_cell and tag not in ('br', 'hr') and (tag in ('table', 'tr', 'td', 'th') or is_block):
            # Separate the blocks in table cells, which cannot have paragraphs
            fb2_out.append(' ')
        if tag in LIST_TAGS:
            self.open_lists.append(OpenList(elem_tree, stylizer))
        if marker:
            self.pending_marker = f'{MARKER_START}{escape(marker)}{MARKER_END}'
        if tag == 'a' and (href := elem_tree.attrib.get('href', None)) and 'a' not in tag_stack + tags:
            if urlparse(href).netloc:
                fb2_href = quote_url(href)
            else:
                # Links to elements that are not in the output are removed by resolve_links()
                fb2_id = self.link_targets.get(self.link_target(page, href) or '')
                fb2_href = f'#{fb2_id}' if fb2_id else ''
            if fb2_href:
                p_txt, p_tag = self.ensure_p()
                fb2_out += p_txt
                tags += p_tag
                self.link_start_tag = f'<a l:href="{escape(fb2_href, {'"': '&quot;'})}">'
                fb2_out.append(self.link_start_tag)
                tags.append('a')
        if tag == 'b' or style['font-weight'] in ('bold', 'bolder'):
            s_out, s_tags = self.handle_simple_tag('strong', tag_stack + tags)
            fb2_out += s_out
            tags += s_tags
        if tag == 'i' or style['font-style'] == 'italic':
            s_out, s_tags = self.handle_simple_tag('emphasis', tag_stack + tags)
            fb2_out += s_out
            tags += s_tags
        if tag in ('del', 'strike') or style['text-decoration'] == 'line-through':
            s_out, s_tags = self.handle_simple_tag('strikethrough', tag_stack + tags)
            fb2_out += s_out
            tags += s_tags
        if tag == 'sub':
            s_out, s_tags = self.handle_simple_tag('sub', tag_stack + tags)
            fb2_out += s_out
            tags += s_tags
        if tag == 'sup':
            s_out, s_tags = self.handle_simple_tag('sup', tag_stack + tags)
            fb2_out += s_out
            tags += s_tags

        if self.pending_anchors and (tag == 'img' or (elem_tree.text and elem_tree.text.strip())):
            fb2_out += self.pending_anchors
            self.pending_anchors = []
        fb2_out += anchors

        # The paragraph for the inline content of this element, if there is no open paragraph
        p_tags: list[str] = []
        parents = tag_stack + tags

        # Process element text.
        if elem_tree.text:
            if elem_tree.text.strip():
                p_text, p_tags = self.start_inline_content(parents)
                fb2_out += p_text
                fb2_out += self.take_marker()
            fb2_out += self.text_in_p(elem_tree.text)

        # Process sub-elements and the text after them.
        for item in elem_tree:
            skipped = self.is_skipped(item, stylizer)
            if not skipped:
                if self.is_block(item, stylizer) or self.starts_section(item, page, parents):
                    fb2_out += self.close_tags(p_tags)
                    p_tags = []
                elif any(xhtml_tag(x) == 'img' for x in item.iter(etree.Element)) or ''.join(item.itertext()).strip():
                    p_text, new_p_tags = self.start_inline_content(parents + p_tags)
                    fb2_out += p_text
                    p_tags += new_p_tags
                fb2_out += self.dump_text(item, stylizer, page, parents + p_tags)
            if item.tail:
                if item.tail.strip():
                    p_text, new_p_tags = self.start_inline_content(parents + p_tags)
                    fb2_out += p_text
                    p_tags += new_p_tags
                    fb2_out += self.take_marker()
                if skipped and not item.tail.strip():
                    fb2_out.append(escape(item.tail))
                else:
                    fb2_out += self.text_in_p(item.tail)

        if tag in LIST_TAGS:
            self.open_lists.pop()
        if marker:
            # The item has no content
            fb2_out += self.flush_marker()

        # Close open FB2 tags.
        fb2_out += self.close_tags(p_tags)
        tags.reverse()
        fb2_out += self.close_tags(tags)
        self.block_ended = (self.block_ended or is_block) and bool(self.in_p or self.in_table_cell)

        return fb2_out

    def close_tags(self, tags: list[str]) -> list[str]:
        text: list[str] = []
        for tag in tags:
            text.append(f'</{tag}>')
            if tag == 'p':
                self.in_p = False
                self.block_ended = False

        return text


def find_tests() -> unittest.TestSuite:
    import unittest
    from base64 import standard_b64decode
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from calibre.ebooks.conversion.plumber import Plumber
    from calibre.utils.logging import DevNull

    def convert(files: dict[str, str], toc: dict[str, str], *recommendations: tuple[str, object, int]) -> _Element:
        with TemporaryDirectory() as tdir:
            base = Path(tdir)
            manifest, spine, nav = [], [], []
            for i, (name, body) in enumerate(files.items()):
                (base / name).write_text(f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head>{body}</html>', encoding='utf-8')
                manifest.append(f'<item id="i{i}" href="{name}" media-type="application/xhtml+xml"/>')
                spine.append(f'<itemref idref="i{i}"/>')
            # A 1x1 image that the pages can use
            (base / 'i.png').write_bytes(standard_b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='))
            manifest.append('<item id="img" href="i.png" media-type="image/png"/>')
            for i, (href, title) in enumerate(toc.items()):
                nav.append(f'<navPoint id="n{i}" playOrder="{i + 1}"><navLabel><text>{title}</text></navLabel><content src="{href}"/></navPoint>')
            (base / 'toc.ncx').write_text(
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/><docTitle><text>t</text></docTitle>'
                f'<navMap>{"".join(nav)}</navMap></ncx>',
                encoding='utf-8',
            )
            (base / 'content.opf').write_text(
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>t</dc:title><dc:identifier id="id">x</dc:identifier></metadata>'
                f'<manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>{"".join(manifest)}</manifest>'
                f'<spine toc="ncx">{"".join(spine)}</spine></package>',
                encoding='utf-8',
            )
            dest = base / 'output.fb2'
            plumber = Plumber(str(base / 'content.opf'), str(dest), DevNull())
            plumber.merge_ui_recommendations(list(recommendations))
            plumber.run()
            return safe_xml_fromstring(dest.read_bytes())

    def sections(root: _Element) -> list[tuple[str, str]]:
        def text(elems: list[_Element]) -> str:
            return ' '.join(' '.join(''.join(e.itertext()).split()) for e in elems)

        return [
            (text(s.xpath('*[local-name()="title"]')), text(s.xpath('*[local-name()="p"]')))
            for s in root.xpath('//*[local-name()="body"]/*[local-name()="section"]')
        ]

    class FB2OutputTest(unittest.TestCase):
        def test_literal_entity_text_in_metadata(self) -> None:
            text = '&amp; <x>'
            pml = f'\\vTITLE="{text}"\\v\n\\vAUTHOR="A <x>"\\v\nbody\n'
            recommendations = [(name, text, 3) for name in ('tags', 'series', 'publisher')]
            for name, content, recs, expected in (
                ('a.pml', pml, [], {'book-title': text, 'last-name': '<x>'}),
                ('a.html', '<p>a</p>', recommendations, {'keywords': text, 'publisher': text}),
            ):
                with self.subTest(name=name), TemporaryDirectory() as tdir:
                    src, dest = Path(tdir) / name, Path(tdir) / 'output.fb2'
                    src.write_text(content, encoding='utf-8')
                    plumber = Plumber(str(src), str(dest), DevNull())
                    plumber.merge_ui_recommendations(recs)
                    plumber.run()
                    root = safe_xml_fromstring(dest.read_bytes())
                    description = root.xpath('//*[local-name()="title-info" or local-name()="publish-info"]')
                    actual = {tag: ''.join(t for d in description for t in d.xpath(f'.//*[local-name()="{tag}"]/text()')) for tag in expected}
                    self.assertEqual(actual, expected)
                    if recs:
                        self.assertEqual(root.xpath('//*[local-name()="sequence"]/@name'), [text])

        def test_literal_entity_text(self) -> None:
            root = convert({'a.html': '<body><p>&amp;lt;b&amp;gt; &amp;#60; &amp;copy; &lt;</p></body>'}, {})
            self.assertEqual([p.text for p in root.xpath('//*[local-name()="body"]//*[local-name()="p"]')], ['&lt;b&gt; &#60; &copy; <'])

        def test_external_link_url(self) -> None:
            for url, expected in (
                ('http://x.org/p?a=1&b=2#f', None),
                ('http://x.org:8080/a%20b?q=a+b,c;d', None),
                ('http://bücher.de/ü b', 'http://bücher.de/ü%20b'),
                ('http://x.org\\a\\b', 'http://x.org/a/b'),
                ('http://x.org/100%', 'http://x.org/100%25'),
            ):
                root = convert({'a.html': f'<body><p><a href="{url.replace("&", "&amp;")}">s</a></p></body>'}, {})
                self.assertEqual(root.xpath('//*[local-name()="a"]/@*[local-name()="href"]'), [expected or url])

        def test_sectionize_toc_body_id(self) -> None:
            files = {
                'a.html': '<body id="ch1"><h1>One</h1><p>a</p><p>b</p></body>',
                'b.html': '<body id="ch2"><h1>Two</h1><p>c</p></body>',
            }
            root = convert(files, {'a.html#ch1': 'One', 'b.html#ch2': 'Two'}, ('sectionize', 'toc', 3))
            self.assertEqual(sections(root), [('One', 'a b'), ('Two', 'c')])
            files = {'a.html': '<body><h1 id="ch1">One</h1><p>a</p><h1 id="ch2">Two</h1><p>c</p></body>'}
            root = convert(files, {'a.html#ch1': 'One', 'a.html#ch2': 'Two'}, ('sectionize', 'toc', 3))
            self.assertEqual(sections(root), [('One', 'a'), ('Two', 'c')])
            # A ToC entry for the whole page must not prevent sections for other entries in it
            files = {'a.html': '<body><h1>One</h1><p>a</p><h1 id="ch2">Two</h1><p>c</p></body>'}
            root = convert(files, {'a.html': 'One', 'a.html#ch2': 'Two'}, ('sectionize', 'toc', 3))
            self.assertEqual(sections(root), [('One', 'a'), ('Two', 'c')])

        def test_series_with_quotes(self) -> None:
            root = convert({'a.html': '<body><p>a</p></body>'}, {}, ('series', 'The "Lost" Tales', 3), ('series_index', 2, 3))
            seq = root.xpath('//*[local-name()="sequence"]')[0]
            self.assertEqual((seq.get('name'), seq.get('number')), ('The "Lost" Tales', '2'))

        def test_text_after_comments_and_hidden_elements(self) -> None:
            body = (
                '<body><p>a<!-- c --> 1 &lt; 2 &amp; b</p><!-- c -->x &lt; y<p>c<span style="display:none">h</span> 3 &lt; 4 &amp; d</p>'
                '<table><tr><td><!-- c -->5 &lt; 6 &amp; e</td></tr></table></body>'
            )
            root = convert({'a.html': body}, {})
            self.assertEqual(sections(root), [('', 'a 1 < 2 & b x < y c 3 < 4 & d')])
            self.assertEqual(root.xpath('string(//*[local-name()="td"])'), '5 < 6 & e')

        def test_comments_do_not_split_paragraphs(self) -> None:
            root = convert({'a.html': '<body><p>one</p>text<!-- c --> more<p>two</p></body>'}, {})
            self.assertEqual([''.join(p.itertext()) for p in root.xpath('//*[local-name()="p"]')], ['one', 'text more', 'two'])

        def test_lists(self) -> None:
            def check(body: str, *expected: str) -> None:
                root = convert({'a.html': f'<body>{body}</body>'}, {})
                self.assertEqual([' '.join(''.join(p.itertext()).split()) for p in root.xpath('//*[local-name()="p"]')], list(expected), body)

            check('<ul><li>a</li><li><b>b</b> c</li></ul><p>d</p>', '\u2022 a', '\u2022 b c', 'd')
            check('<ol start="3"><li>a</li><li value="7">b</li><li>c</li></ol>', '3. a', '7. b', '8. c')
            check('<ol reversed="reversed" type="a"><li>a</li><li>b</li></ol><ol type="I" start="4"><li>c</li></ol>', 'b. a', 'a. b', 'IV. c')
            check('<ol start="-1"><li>a</li></ol><ol type="i" start="0"><li>b</li></ol>', '-1. a', '0. b')
            # the marker is in the first paragraph of the item
            check('<ol><li><p>a</p><p>b</p></li><li> <div><p><i>c</i></p></div>d</li></ol>', '1. a', 'b', '2. c', 'd')
            check('<ol><li><p style="margin-top: 3em">a</p></li><li></li><li>b</li></ol>', '1. a', '2.', '3. b')
            # nested lists
            check('<ol><li>a<ul><li>b</li></ul>c</li><li><ol><li>d</li></ol></li><li>e</li></ol>', '1. a', '\u25e6 b', 'c', '2.', '1. d', '3. e')
            # items with no marker
            check(
                '<ol><li>a</li><li style="display: none">b</li><li style="list-style-type: none">c</li><li style="display: block">d</li><li>e</li></ol>',
                '1. a', 'c', 'd', '3. e',
            )  # fmt: skip
            check('<ul style="list-style-type: \'&lt;- \'"><li>a</li></ul>', '<- a')
            # control characters, from CSS escapes, are removed from custom markers
            check('<ul style="list-style-type: \'\\1 x\\2 \\8 \'"><li>a</li></ul>', 'x a')
            # items with no content do not put their markers on what follows
            check('<ol><li>a</li><li></li></ol><p>d</p>', '1. a', '2.', 'd')
            check('<ul><li><span> </span></li></ul><h1>d</h1>', '\u2022', 'd')
            check('<ol><li><table><tr><td>c</td></tr></table></li></ol><p>d</p>', '1.', 'd')
            # empty paragraphs around blocks in formatted text and links
            check('<ol><li style="font-weight: bold; font-style: italic"><p>a</p></li></ol>', '1. a')
            check('<ol><li><a href="http://x.org/"><div>a</div></a></li></ol>', '1. a')
            check('<a href="http://x.org/"><div>a</div></a><p>b</p>', 'a', 'b')
            # a link target in such a link is kept
            root = convert({'a.html': '<body><p><a href="#n">s</a></p><a id="n" href="http://x.org/"><div>a</div></a></body>'}, {})
            self.assertEqual([''.join(p.itertext()) for p in root.xpath('//*[local-name()="p"]')], ['s', 'a'])
            self.assertEqual(root.xpath('string(//*[@id="link0"])'), 'a')
            # the marker is not part of the formatting or link of the content
            for body in ('<b>a</b>', '<i><b>a</b></i>', '<a href="http://x.org/">a</a>', '<p><sup>a</sup></p>', '<img src="i.png"/>'):
                root = convert({'a.html': f'<body><ol><li>{body}</li></ol></body>'}, {})
                self.assertEqual([p.text for p in root.xpath('//*[local-name()="body"]//*[local-name()="p"]')], ['1. '], body)
            # linked items
            root = convert({'a.html': '<body><p><a href="#n">s</a></p><ol><li id="n"><p>a</p></li></ol></body>'}, {})
            a = root.xpath('//*[local-name()="a"]')[0]
            target = root.xpath('//*[@id=$id]', id=a.get('{http://www.w3.org/1999/xlink}href')[1:])[0]
            self.assertEqual(''.join(target.itertext()), '1. a')
            root = convert({'a.html': '<body><table><tr><td><ol><li><p>a</p></li><li>b</li></ol></td></tr></table></body>'}, {})
            self.assertEqual(' '.join(root.xpath('string(//*[local-name()="td"])').split()), '1. a 2. b')

        def test_block_and_inline_content(self) -> None:
            def check(body: str, *expected: str) -> None:
                root = convert({'a.html': f'<body>{body}</body>'}, {})
                self.assertEqual([' '.join(''.join(p.itertext()).split()) for p in root.xpath('//*[local-name()="p"]')], list(expected), body)

            # inline elements do not split the text around them
            check('<blockquote>He said <i>no</i> to <b>me</b>.</blockquote><p>x</p>', 'He said no to me.', 'x')
            check('<dl><dt>Term <b>1</b></dt><dd>The <i>text</i> of it</dd></dl>', 'Term 1', 'The text of it')
            check('one <b>two</b> three<p>four</p>five <i>six</i>', 'one two three', 'four', 'five six')
            # block elements are separate paragraphs, also in an open paragraph
            check('<div><p>one</p><h2>two</h2><p>three</p></div>', 'one', 'two', 'three')
            check('<div><p>one</p>two <b>three</b> four</div>', 'one', 'two three four')
            check('<div>one<blockquote>two</blockquote><b>three</b> four<pre>five</pre></div>', 'one', 'two', 'three four', 'five')
            check('<ul><li>one<ul><li>two</li></ul>three</li><li>four</li></ul>', '\u2022 one', '\u25e6 two', 'three', '\u2022 four')
            check('<div><b><span>one</span><span style="display:block">two</span>three</b></div>', 'one', 'two', 'three')
            # floated inline elements, such as drop caps, do not split words
            drop_cap = '<span style="display:block; float:left">T</span>he end.'
            check(f'<p>{drop_cap}</p>', 'The end.')
            check(f'<blockquote>{drop_cap}</blockquote>', 'The end.')
            root = convert({'a.html': f'<body><table><tr><td>{drop_cap}</td></tr></table></body>'}, {})
            self.assertEqual(root.xpath('string(//*[local-name()="td"])'), 'The end.')
            check('<p><span style="display:block">one</span>two</p>', 'one', 'two')
            for display in ('flex', 'flow-root', 'grid'):
                check(f'<p>one<span style="display:{display}">two</span>three</p>', 'one', 'two', 'three')
            root = convert({'a.html': '<body><table><tr><td><p>one</p>two <b>three</b></td></tr></table></body>'}, {})
            self.assertEqual(' '.join(root.xpath('string(//*[local-name()="td"])').split()), 'one two three')

        def test_wrapped_images_after_blocks(self) -> None:
            for wrapper in ('a href="http://example.com"', 'b', 'span'):
                name = wrapper.split()[0]
                root = convert({'a.html': f'<body><div><h2>one</h2><{wrapper}><img src="i.png"/></{name}></div></body>'}, {})
                paragraphs = root.xpath('//*[local-name()="p"]')
                self.assertEqual([(''.join(p.itertext()), len(p.xpath('.//*[local-name()="image"]'))) for p in paragraphs], [('one', 0), ('', 1)])
                # no empty link is left behind in the heading
                self.assertEqual(len(root.xpath('//*[local-name()="a"]')), int(name == 'a'))

        def test_inline_content_and_sections(self) -> None:
            files = {'a.html': '<body>a <b>b</b> c <span id="ch1">One</span> d <i>e</i> f<p>g</p></body>'}
            root = convert(files, {'a.html#ch1': 'One'}, ('sectionize', 'toc', 3))
            self.assertEqual(sections(root), [('', 'a b c'), ('One', 'd e f g')])
            self.assertEqual(len(root.xpath('//*[local-name()="section"]/*[local-name()="p"]')), 3)

        def test_tables(self) -> None:
            body = (
                '<body><p>before <b>bold<br/>x</b></p>'
                '<table><caption>The <i>caption</i></caption><thead><tr><th>h1</th><th>h2</th></tr></thead>'
                '<tbody><tr><td><p>a</p><p>b <i>c</i></p></td><td colspan="2" rowspan="x">d<br/>e</td></tr>'
                '<tr style="display:none"><td>hidden</td></tr><tr></tr>'
                '<tr><td><table><tr><td>n1</td><td>n2</td></tr></table></td><td>f</td></tr></tbody></table>'
                '<p><b>in p <span style="display:table"><span style="display:table-row">'
                '<span style="display:table-cell">css</span></span></span> after</b></p>'
                '<div style="display:table">no rows</div></body>'
            )
            root = convert({'a.html': body}, {})

            def xpath(expr: str) -> list[_Element]:
                return root.xpath(expr.replace('fb:', '*[local-name()="').replace('#', '"]'))

            def text(e: _Element) -> str:
                return ' '.join(''.join(e.itertext()).split())

            tables = xpath('//fb:table#')
            self.assertEqual(len(tables), 2)
            # tables are not in paragraphs and cells have no paragraphs
            self.assertFalse(xpath('//fb:p#//fb:table#'))
            self.assertFalse(xpath('//fb:table#//fb:p#'))
            rows = [[(str(c.tag).rpartition('}')[2], text(c), dict(c.attrib)) for c in tr] for tr in tables[0]]
            self.assertEqual(
                rows,
                [
                    [('th', 'h1', {}), ('th', 'h2', {})],
                    [('td', 'a b c', {}), ('td', 'd e', {'colspan': '2'})],
                    [('td', 'n1 n2', {}), ('td', 'f', {})],
                ],
            )
            self.assertEqual(xpath('//fb:td#/fb:emphasis#')[0].text, 'c')
            self.assertEqual([text(c) for c in tables[1].iter('{*}td')], ['css'])
            # the open paragraph and its formatting are closed before the table and reopened after it
            self.assertEqual([text(p) for p in xpath('//fb:section#/fb:p#')], ['before bold', 'x', 'The caption', 'in p', 'after', 'no rows'])
            self.assertEqual([text(p) for p in xpath('//fb:section#/fb:p#/fb:strong#')], ['bold', 'x', 'in p', 'after'])

        def test_tables_not_converted(self) -> None:
            def check(body: str, expected_sections: list[tuple[str, str]], toc: dict[str, str] | None = None) -> None:
                root = convert({'a.html': body}, toc or {}, ('sectionize', 'toc', 3))
                self.assertFalse(root.xpath('//*[local-name()="table"]'), body)
                self.assertEqual(sections(root), expected_sections)

            # content outside the cells is not lost
            check(
                '<body><table>T0<tr><td>a</td>t1</tr><td>stray</td><tr><td>b</td></tr>after</table></body>',
                [('', 'T0 a t1 stray b after')],
            )
            # the section title comes first
            check(
                '<body id="ch1"><table><tr><td>c1</td></tr></table><h1>Chapter</h1><p>text</p></body>',
                [('c1', 'Chapter text')],
                {'a.html#ch1': 'One'},
            )
            # tables used for layout keep their sections
            check(
                '<body><table><tr><td><h1 id="c1">One</h1><p>a</p><h1 id="c2">Two</h1><p>b</p></td></tr></table></body>',
                [('One', 'a'), ('Two', 'b')],
                {'a.html#c1': 'One', 'a.html#c2': 'Two'},
            )
            root = convert(
                {
                    'a.html': '<body><div style="display:table"><div style="display:table-caption">cap</div><div style="display:table-row">'
                    '<div style="display:table-cell">x</div></div></div></body>'
                },
                {},
            )
            self.assertEqual([''.join(p.itertext()) for p in root.xpath('//*[local-name()="section"]/*[local-name()="p"]')], ['cap'])
            self.assertEqual(len(root.xpath('//*[local-name()="td"]')), 1)

        def test_internal_links(self) -> None:
            files = {
                'a.html': '<body><p>See <a href="b.html#n1">note</a>, <a href="b.html">file</a>, <a href="#h">head</a>,'
                ' <a href="#missing">missing <b>bold</b></a> and <a href="http://x.com/?a=1&amp;b=2">ext</a>.</p>'
                '<h2 id="h">Heading</h2><p>t <a href="#tbl">table</a> <a href="b.html#empty">empty</a></p>'
                '<table id="tbl"><tr><td>cell</td></tr></table></body>',
                'b.html': '<body><p>The <span id="n1">note</span> text</p><p id="empty"></p><p>after empty</p></body>',
            }
            root = convert(files, {})
            xlink = '{http://www.w3.org/1999/xlink}href'
            links = {''.join(a.itertext()): a.get(xlink) or '' for a in root.iter('{*}a')}
            self.assertEqual(set(links), {'note', 'file', 'head', 'ext', 'table', 'empty'})
            self.assertTrue(links['ext'].startswith('http://x.com/'))

            def target(text: str) -> str:
                (e,) = root.xpath(f'//*[@id="{links[text][1:]}"]')
                return ' '.join(''.join(e.itertext()).split())

            self.assertEqual(target('note'), 'The note text')
            self.assertEqual(target('file'), 'The note text')
            self.assertEqual(target('head'), 'Heading')
            self.assertEqual(target('table'), 'cell')
            self.assertEqual(target('empty'), 'after empty')
            # links to the same element use the same id
            self.assertEqual(links['note'], links['file'])
            # the text of links whose target is not in the output is kept
            (p,) = root.xpath('//*[local-name()="p" and starts-with(., "See")]')
            self.assertIn('missing bold and ext.', ' '.join(''.join(p.itertext()).split()))
            self.assertFalse(list(root.iter(etree.ProcessingInstruction)))

        def test_internal_links_with_long_text_and_emoji(self) -> None:
            # Only fails without the bytes parsing in fb2mlize_spine() with affected libxml2 builds, such as the one in calibre 9.21 on Windows
            text = 'one two three four five six seven eight nine ten ' * 400
            files = {'a.html': f'<body><p>See <a href="#h">the heading</a> \U0001f600 {text}</p><h2 id="h">Heading</h2><p>\U0001f600 end</p></body>'}
            root = convert(files, {})
            (a,) = root.iter('{*}a')
            href = a.get('{http://www.w3.org/1999/xlink}href') or ''
            self.assertTrue(href.startswith('#'))
            (target,) = root.xpath(f'//*[@id="{href[1:]}"]')
            self.assertEqual(''.join(target.itertext()).strip(), 'Heading')
            body = ''.join(root.xpath('//*[local-name()="body"]')[0].itertext())
            self.assertEqual(body.count('\U0001f600'), 2)
            self.assertIn('ten one two', body)

        def test_internal_links_with_sections(self) -> None:
            files = {
                'a.html': '<body><h1 id="c1">One</h1><p>a <a href="b.html">to two</a> <a href="#n">x<br/>y</a></p>'
                '<p id="n">note</p><p><a name="n"></a>again</p></body>',
                'b.html': '<body><h1 id="c2">Two</h1><p>b</p></body>',
            }
            root = convert(files, {'a.html#c1': 'One', 'b.html#c2': 'Two'}, ('sectionize', 'toc', 3))
            xlink = '{http://www.w3.org/1999/xlink}href'
            # the start of a file is in the section of its first content
            self.assertEqual(sections(root), [('One', 'a to two x y note again'), ('Two', 'b')])
            ids = [e.get('id') for e in root.iter() if e.get('id')]
            self.assertEqual(len(ids), len(set(ids)))
            targets = {}
            for a in root.iter('{*}a'):
                href = a.get(xlink) or ''
                (target,) = root.xpath(f'//*[@id="{href[1:]}"]')
                targets.setdefault(''.join(a.itertext()), []).append(' '.join(''.join(target.itertext()).split()))
            # the link is reopened after the line break
            self.assertEqual(targets, {'to two': ['Two'], 'x': ['note'], 'y': ['note']})

    return unittest.defaultTestLoader.loadTestsFromTestCase(FB2OutputTest)
