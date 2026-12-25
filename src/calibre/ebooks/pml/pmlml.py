# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Transform OEB content into PML markup
"""

import re
from typing import TYPE_CHECKING

from lxml import etree

from calibre.ebooks.pdb.ereader import image_name
from calibre.ebooks.pml import unipmlcode
from calibre.utils.localization import _
from calibre.utils.xml_parse import safe_xml_fromstring

if TYPE_CHECKING:
    from collections.abc import Iterable
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import TOC, Manifest, OEBBook
    from calibre.ebooks.oeb.stylizer import Stylizer
    from calibre.utils.logging import Log

TAG_MAP = {
    'b': 'B',
    'strong': 'B',
    'i': 'i',
    'small': 'k',
    'sub': 'Sb',
    'sup': 'Sp',
    'big': 'l',
    'del': 'o',
    'h1': 'x',
    'h2': 'X0',
    'h3': 'X1',
    'h4': 'X2',
    'h5': 'X3',
    'h6': 'X4',
    '!--': 'v',
}

STYLES = [
    ('font-weight', {'bold': 'B', 'bolder': 'B'}),
    ('font-style', {'italic': 'i'}),
    ('text-decoration', {'underline': 'u'}),
    ('text-align', {'right': 'r', 'center': 'c'}),
]

BLOCK_TAGS = [
    'p',
    'div',
]

BLOCK_STYLES = [
    'block',
]

LINK_TAGS = [
    'a',
]

IMAGE_TAGS = [
    'img',
]

SEPARATE_TAGS = [
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'hr',
    'img',
    'li',
    'tr',
]


def curl_quotes(text: str) -> str:
    # For use in quoted PML code values, which cannot contain double quotes
    return re.sub(r'(?<![^\s([{])"', '\u201c', text).replace('"', '\u201d')


class PMLMLizer:
    def __init__(self, log: Log) -> None:
        self.log = log
        self.image_hrefs = {}
        self.link_hrefs = {}

    def extract_content(self, oeb_book: OEBBook, opts: Values) -> str:
        self.log.info('Converting XHTML to PML markup...')
        self.oeb_book = oeb_book
        self.opts = opts

        # This is used for adding \CX tags chapter markers. This is separate
        # from the optional inline toc.
        self.toc = {}
        self.create_flat_toc(self.oeb_book.toc)

        return self.pmlmlize_spine()

    def create_flat_toc(self, nodes: Iterable[TOC], level: int = 0) -> None:
        for item in nodes:
            if item.href is not None:
                href, mid, id = item.href.partition('#')
                self.get_anchor_id(href, id)
                if not self.toc.get(href, None):
                    self.toc[href] = {}
                self.toc[href][id] = (item.title, level)
            self.create_flat_toc(item.nodes, level + 1)

    def pmlmlize_spine(self) -> str:
        self.image_hrefs = {}
        self.link_hrefs = {}
        output = ['']
        output.append(self.get_cover_page())
        text = self.get_text()
        output.append(self.get_toc(text))
        output.append(text)
        output = ''.join(output)
        output = self.clean_text(output)
        return output

    def get_cover_page(self) -> str:
        from calibre.ebooks.oeb.base import XHTML
        from calibre.ebooks.oeb.stylizer import Stylizer

        output = ''
        if 'cover' in self.oeb_book.guide:
            output += '\\m="cover.png"\n'
            self.image_hrefs[self.oeb_book.guide['cover'].href] = 'cover.png'
        if 'titlepage' in self.oeb_book.guide:
            self.log.debug('Generating title page...')
            href = self.oeb_book.guide['titlepage'].href
            item = self.oeb_book.manifest.hrefs[href]
            if item.spine_position is None:
                root = item.data
                assert isinstance(root, etree._Element)  # the titlepage is an (X)HTML document
                stylizer = Stylizer(root, item.href, self.oeb_book, self.opts, self.opts.output_profile)
                body = root.find(XHTML('body'))
                assert body is not None
                output += ''.join(self.dump_text(body, stylizer, item))
        return output

    def get_toc(self, text: str) -> str:
        if not getattr(self.opts, 'inline_toc', False) or not self.oeb_book.toc.count():
            return ''
        self.log.debug('Generating table of contents...')
        anchors = set(re.findall(r'(?<=\\Q=").+?(?=")', text))
        toc = ['\\B{}\\B\n\n'.format(self.prepare_string_for_pml(_('Table of Contents:')))]

        def add_nodes(nodes: Iterable[TOC], level: int) -> None:
            for node in nodes:
                title = self.prepare_string_for_pml(node.title or '')
                if title.strip():
                    if level:
                        toc.append(f'\\T="{min(level, 4) * 5}%"')
                    aid = None
                    if node.href:
                        href, sep, frag = node.href.partition('#')
                        aid = self.get_anchor_id(href, frag)
                    if aid in anchors:
                        toc.append(f'\\q="#{aid}"{title}\\q\n\n')
                    else:
                        self.log.warn(f'Table of Contents entry {node.title!r} does not point to a location in the book, not linking it')
                        toc.append(f'{title}\n\n')
                add_nodes(node.nodes, level + 1)

        add_nodes(self.oeb_book.toc.nodes, 0)
        # Add a page break unless the text already starts with one
        if re.match(r'\s*(\\Q="[^"]*"\s*)*\\p', text) is None:
            toc.append('\\p\n')
        return ''.join(toc)

    def get_text(self) -> str:
        from calibre.ebooks.oeb.base import XHTML
        from calibre.ebooks.oeb.stylizer import Stylizer

        text = ['']
        for item in self.oeb_book.spine:
            self.log.debug(f'Converting {item.href} to PML markup...')
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            content = etree.tostring(root, encoding='unicode')
            content = self.prepare_text(content)
            content = safe_xml_fromstring(content)
            stylizer = Stylizer(content, item.href, self.oeb_book, self.opts, self.opts.output_profile)
            text.append(self.add_page_anchor(item))
            body = content.find(XHTML('body'))
            assert body is not None  # spine items always have a body, see parse_html()
            text += self.dump_text(body, stylizer, item)
        return ''.join(text)

    def add_page_anchor(self, page: Manifest.Item) -> str:
        return self.get_anchor(page, '')

    def get_anchor_id(self, href: str, aid: str) -> str:
        aid = f'{href}#{aid}'
        if aid not in self.link_hrefs.keys():
            self.link_hrefs[aid] = f'calibre_link-{len(self.link_hrefs.keys())}'
        aid = self.link_hrefs[aid]
        return aid

    def get_anchor(self, page: Manifest.Item, aid: str) -> str:
        aid = self.get_anchor_id(page.href, aid)
        return rf'\Q="{aid}"'

    def remove_newlines(self, text: str) -> str:
        text = text.replace('\r\n', ' ')
        text = text.replace('\n', ' ')
        text = text.replace('\r', ' ')
        return text

    def prepare_string_for_pml(self, text: str) -> str:
        text = self.remove_newlines(text)
        # Replace \ with \\ so \ in the text is not interpreted as
        # a pml code.
        text = text.replace('\\', '\\\\')
        # Replace sequences of \\c \\c with pml sequences denoting
        # empty lines.
        text = text.replace('\\\\c \\\\c', '\\c \n\\c\n')
        return text

    def prepare_content(self, text: str, container: _Element | None) -> str:
        """
        Prepare text from the book that is inside container. Line breaks are
        kept if it is preformatted.
        """
        from calibre.ebooks.oeb.base import XHTML

        pre = XHTML('pre')
        if container is not None and (container.tag == pre or next(container.iterancestors(pre), None) is not None):
            return text.replace('\\', '\\\\')
        return self.prepare_string_for_pml(text)

    def prepare_text(self, text: str) -> str:
        # Replace empty paragraphs with \c pml codes used to denote empty lines.
        text = re.sub(r'(?<=</p>)\s*<p[^>]*>[\xc2\xa0\s]*</p>', r'\\c\n\\c', text)
        return text

    def clean_text(self, text: str) -> str:
        # Remove excessive \p tags
        text = re.sub(r'\\p\s*\\p', '', text)

        # Remove anchors that do not have links
        anchors = set(re.findall(r'(?<=\\Q=").+?(?=")', text))
        links = set(re.findall(r'(?<=\\q="#).+?(?=")', text))
        for unused in anchors.difference(links):
            text = text.replace(rf'\Q="{unused}"', '')

        # Remove \Cn tags that are within \x and \Xn tags
        text = re.sub(
            r'(?msu)(?P<t>\\(x|X[0-4]))(?P<a>.*?)(?P<c>\\C[0-4]\s*=\s*"[^"]*")(?P<b>.*?)(?P=t)',
            r'\g<t>\g<a>\g<b>\g<t>',
            text,
        )

        # Replace bad characters.
        text = text.replace('\xc2', '')
        text = text.replace('\xa0', ' ')

        # Turn all characters that cannot be represented by themself into their
        # PML code equivalent
        text = re.sub(r'[^\x00-\x7f]', lambda x: unipmlcode(x.group()), text)

        # Remove excess spaces at beginning and end of lines
        text = re.sub(r'(?m)^[ ]+', '', text)
        text = re.sub(r'(?m)[ ]+$', '', text)

        # Remove excessive spaces
        text = re.sub(r'[ ]{2,}', ' ', text)

        # Condense excessive \c empty line sequences.
        text = re.sub(r'(\\c\s*\\c\s*){2,}', r'\\c \n\\c\n', text)

        # Remove excessive newlines.
        text = re.sub(r'\n[ ]+\n', '\n\n', text)
        if self.opts.remove_paragraph_spacing:
            text = re.sub(r'\n{2,}', '\n', text)
            # Only indent lines that don't have special formatting
            text = re.sub(
                r'(?imu)^(?P<text>.+)$',
                lambda mo: mo.group('text') if re.search(r'\\[XxCmrctTp]', mo.group('text')) else '        {}'.format(mo.group('text')),
                text,
            )
        else:
            text = re.sub(r'\n{3,}', '\n\n', text)

        return text

    def dump_text(self, elem: _Element, stylizer: Stylizer, page: Manifest.Item, tag_stack: list[str] | None = None) -> list[str]:
        from calibre.ebooks.oeb.base import XHTML_NS, barename, namespace

        if tag_stack is None:
            tag_stack = []
        if not isinstance(elem.tag, str) or namespace(elem.tag) != XHTML_NS:
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) == XHTML_NS and elem.tail:
                return [self.prepare_content(elem.tail, elem.getparent())]
            return []

        text = []
        tags = []
        style = stylizer.style(elem)

        if style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden':
            if hasattr(elem, 'tail') and elem.tail:
                return [self.prepare_content(elem.tail, elem.getparent())]
            return []

        tag = barename(elem.tag)

        # Are we in a paragraph block?
        if tag in BLOCK_TAGS or style['display'] in BLOCK_STYLES:
            tags.append('block')

        # Process tags that need special processing and that do not have inner
        # text. Usually these require an argument.
        if tag in IMAGE_TAGS:
            if elem.attrib.get('src', None):
                if page.abshref(elem.attrib['src']) not in self.image_hrefs.keys():
                    if len(self.image_hrefs.keys()) == 0:
                        self.image_hrefs[page.abshref(elem.attrib['src'])] = 'cover.png'
                    else:
                        self.image_hrefs[page.abshref(elem.attrib['src'])] = image_name(f'{len(self.image_hrefs.keys())}.png', self.image_hrefs.keys()).strip(
                            '\x00'
                        )
                text.append('\\m="{}"'.format(self.image_hrefs[page.abshref(elem.attrib['src'])]))
        elif tag == 'hr':
            w = r'\w'
            width = elem.get('width')
            if width:
                if not width.endswith('%'):
                    width += '%'
                w += f'="{width}"'
            else:
                w += '="50%"'
            text.append(w)
        elif tag == 'br':
            text.append('\n\\c \n\\c\n')

        # TOC markers.
        toc_name = elem.attrib.get('name', None)
        toc_id = elem.attrib.get('id', None)
        # Only write the TOC marker if the tag isn't a heading and we aren't in one.
        if (
            (toc_id or toc_name)
            and tag not in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6')
            and 'x' not in tag_stack + tags
            and 'X0' not in tag_stack + tags
            and 'X1' not in tag_stack + tags
            and 'X2' not in tag_stack + tags
            and 'X3' not in tag_stack + tags
            and 'X4' not in tag_stack + tags
        ):
            toc_page = page.href
            if self.toc.get(toc_page, None):
                for toc_x in (toc_name, toc_id):
                    toc_title, toc_depth = self.toc[toc_page].get(toc_x, (None, 0))
                    if toc_title:
                        toc_depth = max(min(toc_depth, 4), 0)
                        text.append(rf'\C{toc_depth}="{curl_quotes(toc_title)}"')

        # Process style information that needs holds a single tag.
        # Commented out because every page in an OEB book starts with this style.
        if style['page-break-before'] == 'always':
            text.append(r'\p')

        # Process basic PML tags.
        pml_tag = TAG_MAP.get(tag)
        if pml_tag and pml_tag not in tag_stack + tags:
            text.append(rf'\{pml_tag}')
            tags.append(pml_tag)

        # Special processing of tags that require an argument.
        # Anchors links
        if tag in LINK_TAGS and 'q' not in tag_stack + tags:
            href = elem.get('href')
            if href:
                href = page.abshref(href)
                if '://' not in href:
                    if '#' not in href:
                        href += '#'
                    if href not in self.link_hrefs.keys():
                        self.link_hrefs[href] = f'calibre_link-{len(self.link_hrefs.keys())}'
                    href = f'#{self.link_hrefs[href]}'
                    text.append(rf'\q="{href}"')
                    tags.append('q')

        # Anchor ids
        id_name = elem.get('id')
        name_name = elem.get('name')
        for name_x in (id_name, name_name):
            if name_x:
                text.append(self.get_anchor(page, name_x))

        # Processes style information
        for s in STYLES:
            style_tag = s[1].get(style[s[0]], None)
            if style_tag and style_tag not in tag_stack + tags:
                text.append(rf'\{style_tag}')
                tags.append(style_tag)

        # margin left
        indent = ''
        try:
            mms = int(float(style.marginLeft) * 100 / style.height)
            if mms:
                indent = rf'\T="{mms}%"'
                text.append(indent)
        except Exception:
            pass

        # Soft scene breaks.
        try:
            ems = round((float(style.marginTop) / style.fontSize) - 1)
            if ems >= 1:
                text.append('\n\\c \n\\c\n')
        except Exception:
            pass

        content_start = len(text)

        # Process text within this tag.
        if hasattr(elem, 'text') and elem.text:
            text.append(self.prepare_content(elem.text, elem))

        # Process inner tags
        for item in elem:
            text += self.dump_text(item, stylizer, page, tag_stack + tags)

        # An indent applies only to its own line, so repeat it on every line of
        # preformatted text
        if indent and tag == 'pre':
            content = ''.join(text[content_start:])
            text[content_start:] = [re.sub(r'\n(?![ \t]*(?:$|\n|\\[cr]))', lambda m: '\n' + indent, content)]

        # Close opened tags.
        tags.reverse()
        text += self.close_tags(tags)

        # if tag in SEPARATE_TAGS:
        #     text.append('\n\n')

        if style['page-break-after'] == 'always':
            text.append(r'\p')

        # Process text after this tag but not within another.
        if hasattr(elem, 'tail') and elem.tail:
            text.append(self.prepare_content(elem.tail, elem.getparent()))

        return text

    def close_tags(self, tags: list[str]) -> list[str]:
        text = []
        for tag in tags:
            # block isn't a real tag we just use
            # it to determine when we need to start
            # a new text block.
            if tag == 'block':
                text.append('\n\n')
            # closing \c and \r need to be placed
            # on the next line per PML spec.
            elif tag in ('c', 'r'):
                text.append(f'\n\\{tag}')
            else:
                text.append(rf'\{tag}')
        return text
