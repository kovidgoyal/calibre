# License: GPLv3

"""Render the CLI PDF output with a separate WeasyPrint executable."""

import os
import shutil
import subprocess
from base64 import b64encode
from copy import deepcopy
from pathlib import Path

from kgcss import Stylesheet, replace_urls
from lxml import etree

from calibre.constants import iswindows
from calibre.ebooks.oeb.base import XPath, rewrite_links, urlnormalize
from calibre.ptempfile import TemporaryDirectory


def weasyprint_executable():
    name = 'weasyprint.exe' if iswindows else 'weasyprint'
    # Conversion can change the working directory to one populated by the book.
    for directory in os.get_exec_path():
        if os.path.isabs(directory) and (executable := shutil.which(os.path.join(directory, name))):
            return executable
    raise SystemExit(_('PDF output in the CLI build requires WeasyPrint 70 or newer on PATH.'))


def html_for_pdf(oeb, opts):
    root = etree.Element('html')
    head = etree.SubElement(root, 'head')
    etree.SubElement(head, 'meta', charset='utf-8')
    etree.SubElement(head, 'title').text = str(oeb.metadata.title[0]) if oeb.metadata.title else ''
    for creator in oeb.metadata.creator:
        etree.SubElement(head, 'meta', name='author', content=str(creator))
    body = etree.SubElement(root, 'body')
    asset_urls = {}

    def resource_url(page, url):
        if url.startswith(('data:', '#')):
            return url
        href = urlnormalize(page.abshref(url))
        target = oeb.manifest.hrefs.get(href)
        if target is None:
            return url
        if href not in asset_urls:
            # Reserve a cache entry to break cycles in CSS imports.
            asset_urls[href] = url
            data = target.data
            if isinstance(data, Stylesheet):
                sheet = deepcopy(data)
                replace_urls(sheet, lambda link: resource_url(target, link))
                data = sheet.css_text
                if isinstance(data, str):
                    data = data.encode('utf-8')
            if isinstance(data, bytes):
                encoded = b64encode(data).decode('ascii')
                asset_urls[href] = f'data:{target.media_type};base64,{encoded}'
        return asset_urls[href]

    copied_styles = set()
    for item in oeb.spine:
        if not isinstance(item.data, etree._Element):
            continue
        page = deepcopy(item.data)
        rewrite_links(page, lambda link: resource_url(item, link))
        for style in XPath('./h:head/h:style | ./h:head/h:link[@rel="stylesheet"]')(page):
            key = etree.tostring(style, with_tail=False)
            if key not in copied_styles:
                copied_styles.add(key)
                head.append(style)
        for source in XPath('./h:body')(page):
            section = etree.SubElement(body, 'section', attrib=dict(source.attrib))
            section.text = source.text
            section.extend(source)
            section.set('class', section.get('class', '') + ' calibre-pdf-spine')

    if not len(body):
        raise ValueError(_('The book has no renderable HTML for PDF output.'))
    margins = ' '.join(f'{getattr(opts, f"pdf_page_margin_{edge}"):g}pt' for edge in ('top', 'right', 'bottom', 'left'))
    etree.SubElement(head, 'style').text = (
        f'@page {{ size: {opts.paper_size}; margin: {margins}; }}\n'
        f'html {{ font-size: {opts.pdf_default_font_size}px; }}\n'
        '.calibre-pdf-spine + .calibre-pdf-spine { break-before: page; }\n'
        'img, svg { max-width: 100%; }'
    )
    return etree.tostring(root, method='html', encoding='utf-8')


def convert(oeb, output, opts):
    executable = weasyprint_executable()
    output = Path(output).absolute()
    with TemporaryDirectory(dir=str(output.parent)) as tdir:
        dest = Path(tdir) / 'out.pdf'
        # Only resources embedded from the book may be loaded. The input HTML and
        # CSS can otherwise ask the renderer to read local files or visit URLs.
        subprocess.run([executable, '--allowed-protocols', 'data', '-', str(dest)], input=html_for_pdf(oeb, opts), check=True)
        os.replace(dest, output)
