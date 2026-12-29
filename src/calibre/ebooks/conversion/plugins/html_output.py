# License: GPLv3 Copyright: 2010, Fabian Grassl <fg@jusmeum.de>

import os
import re
import shutil
from os.path import abspath, basename, dirname, exists
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

from calibre import CurrentDir
from calibre.customize.conversion import InputFormatPlugin, OptionRecommendation, OutputFormatPlugin
from calibre.ptempfile import PersistentTemporaryDirectory
from calibre.utils.localization import _
from calibre.utils.resources import get_path as P

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import TOC, OEBBook
    from calibre.utils.logging import Log


def relative_href(path: str, start: str) -> str:
    return quote(os.path.relpath(path, start).replace(os.sep, '/'))


def content_href(href: str, output_dir: str, start: str) -> str:
    # The book href is already escaped, but the output directory is a filesystem path.
    path, sep, fragment = href.partition('#')
    return relative_href(os.path.join(output_dir, unquote(path)), start) + sep + fragment


def strip_outer_tag(markup: str, tag: str) -> str:
    # Remove only the opening and closing tags of the serialized element,
    # leaving its text, children and their tails, even when everything is
    # serialized on a single line
    return re.sub(rf'^\s*<{tag}\b[^>]*>|</{tag}>\s*$', '', markup)


class HTMLOutput(OutputFormatPlugin):
    name = 'HTML Output'
    author = 'Fabian Grassl'
    file_type = 'zip'
    commit_name = 'html_output'

    options = {
        OptionRecommendation(name='template_css', help=_('CSS file used for the output instead of the default CSS.')),
        OptionRecommendation(
            name='template_html_index',
            help=_('Template used for generation of the HTML index file instead of the default template. In Mustache format.'),
        ),
        OptionRecommendation(
            name='template_html',
            help=_('Template used for the generation of the HTML contents of the book instead of the default template. In Mustache format.'),
        ),
        OptionRecommendation(
            name='extract_to',
            help=_('Extract the contents of the generated ZIP file to the specified folder. WARNING: The contents of the folder will be deleted.'),
        ),
    }

    recommendations = {('pretty_print', True, OptionRecommendation.HIGH)}

    def generate_toc(self, oeb_book: OEBBook, ref_url: str, output_dir: str) -> _Element:
        """
        Generate table of contents
        """
        from lxml import etree

        from calibre.ebooks.oeb.base import element
        from calibre.utils.cleantext import clean_xml_chars

        with CurrentDir(output_dir):

            def build_node(current_node: TOC, parent: _Element | None = None) -> _Element:
                if parent is None:
                    parent = etree.Element('ul')
                elif len(current_node.nodes):
                    parent = element(parent, ('ul'))
                for node in current_node.nodes:
                    point = element(parent, 'li')
                    href = content_href(node.href, output_dir, dirname(ref_url)) if node.href else ''
                    link = element(point, 'a', href=clean_xml_chars(href))
                    title = node.title
                    if isinstance(title, bytes):
                        title = title.decode('utf-8')
                    if title:
                        title = re.sub(r'\s+', ' ', title)
                    link.text = clean_xml_chars(title)  # ty: ignore[invalid-argument-type] non-root TOC nodes always have a title
                    build_node(node, point)
                return parent

            wrap = etree.Element('div')
            wrap.append(build_node(oeb_book.toc))
            return wrap

    def generate_html_toc(self, oeb_book: OEBBook, ref_url: str, output_dir: str) -> str:
        from lxml import etree

        root = self.generate_toc(oeb_book, ref_url, output_dir)
        # xml_declaration is always off for unicode output, it is not passed as the lxml stubs do not allow it
        return etree.tostring(root, pretty_print=True, encoding='unicode')

    def convert(self, oeb_book: OEBBook, output: str, input_plugin: InputFormatPlugin, opts: Values, log: Log) -> None:
        output_path = output
        import pystache
        from lxml import etree

        from calibre.ebooks.html.meta import EasyMeta
        from calibre.ebooks.metadata import authors_to_string
        from calibre.utils import zipfile

        # read template files
        if opts.template_html_index is not None:
            with open(opts.template_html_index, 'rb') as f:
                template_html_index_data = f.read()
        else:
            template_html_index_data = P('templates/html_export_default_index.mustache', data=True)

        if opts.template_html is not None:
            with open(opts.template_html, 'rb') as f:
                template_html_data = f.read()
        else:
            template_html_data = P('templates/html_export_default.mustache', data=True)

        if opts.template_css is not None:
            with open(opts.template_css, 'rb') as f:
                template_css_data = f.read()
        else:
            template_css_data = P('templates/html_export_default.css', data=True)

        template_html_index = pystache.parse(template_html_index_data.decode('utf-8'))
        template_html = pystache.parse(template_html_data.decode('utf-8'))
        template_css_data = template_css_data.decode('utf-8')
        has_toc = bool(oeb_book.toc.count())

        self.log = log
        self.opts = opts
        meta = EasyMeta(oeb_book.metadata)

        tempdir = os.path.realpath(PersistentTemporaryDirectory())
        output_file = os.path.join(tempdir, basename(re.sub(r'\.zip', '', output_path) + '.html'))
        output_dir = re.sub(r'\.html', '', output_file) + '_files'

        if not exists(output_dir):
            os.makedirs(output_dir)

        css_path = output_dir + os.sep + 'calibreHtmlOutBasicCss.css'
        with open(css_path, 'wb') as f:
            f.write(template_css_data.encode('utf-8'))
        meta_dict = {
            'titles': [{'title': x, 'is_first': i == 0} for i, x in enumerate(meta.titles())],
            'creators': authors_to_string(tuple(meta.creators())),
            'items': list(meta),
        }
        meta_dict['first_title'] = meta_dict['titles'][0]['title'] if meta_dict['titles'] else ''
        basic_template_vars = {
            'meta': meta_dict,
            'has_toc': has_toc,
            'table_of_contents': _('Table of contents'),
            'no_toc': _('No table of contents present'),
            'begin_to_read': _('begin to read'),
            'start': _('start'),
            'prev_page': _('previous page'),
            'next_page': _('next page'),
            'has_link': None,
            'prev_link': None,
            'next_link': None,
        }

        with open(output_file, 'wb') as f:
            nextLink = content_href(oeb_book.spine[0].href, output_dir, dirname(output_file))
            cssLink = relative_href(css_path, dirname(output_file))
            tocUrl = relative_href(output_file, dirname(output_file))
            toc_as_html = self.generate_html_toc(oeb_book, output_file, output_dir) if has_toc else ''
            v = basic_template_vars.copy()
            v.update({
                'toc': toc_as_html,
                'css_link': cssLink,
                'toc_url': tocUrl,
                'next_link': nextLink,
                'first_content_page_link': nextLink,
            })
            t = pystache.render(template_html_index, v)
            if isinstance(t, str):
                t = t.encode('utf-8')
            f.write(t)

        with CurrentDir(output_dir):
            for item in oeb_book.manifest:
                path = abspath(unquote(item.href))
                dir = dirname(path)
                if not exists(dir):
                    os.makedirs(dir)
                if item.spine_position is not None:
                    with open(path, 'wb') as f:
                        pass
                else:
                    with open(path, 'wb') as f:
                        f.write(item.bytes_representation)
                    item.unload_data_from_memory(memory=path)

            for item in oeb_book.spine:
                path = abspath(unquote(item.href))
                dir = dirname(path)
                data = item.data
                assert isinstance(data, etree._Element)
                root = data.getroottree()

                # get & clean HTML <HEAD>-data
                head = root.xpath('//h:head', namespaces={'h': 'http://www.w3.org/1999/xhtml'})[0]
                head_content = etree.tostring(head, pretty_print=True, encoding='unicode')
                head_content = strip_outer_tag(head_content, 'head')
                head_content = re.sub(re.compile(r'\<style.*\/style\>', re.MULTILINE | re.DOTALL), '', head_content)
                head_content = re.sub(r'<(title)([^>]*)/>', r'<\1\2></\1>', head_content)

                # get & clean HTML <BODY>-data
                body = root.xpath('//h:body', namespaces={'h': 'http://www.w3.org/1999/xhtml'})[0]
                ebook_content = etree.tostring(body, pretty_print=True, encoding='unicode')
                ebook_content = strip_outer_tag(ebook_content, 'body')
                ebook_content = re.sub(r'<(div|a|span)([^>]*)/>', r'<\1\2></\1>', ebook_content)

                # generate link to next page
                assert item.spine_position is not None  # set for all items in the spine
                if item.spine_position + 1 < len(oeb_book.spine):
                    nextLink = content_href(oeb_book.spine[item.spine_position + 1].href, output_dir, dir)
                else:
                    nextLink = None

                # generate link to previous page
                if item.spine_position > 0:
                    prevLink = content_href(oeb_book.spine[item.spine_position - 1].href, output_dir, dir)
                else:
                    prevLink = None

                cssLink = relative_href(css_path, dir)
                tocUrl = relative_href(output_file, dir)
                firstContentPageLink = content_href(oeb_book.spine[0].href, output_dir, dir)

                # render template
                def toc() -> None:
                    return

                toc_as_html = self.generate_html_toc(oeb_book, path, output_dir) if has_toc else ''
                v = basic_template_vars.copy()
                v['has_link'] = prevLink or nextLink
                v['prev_link'] = prevLink
                v['next_link'] = nextLink
                v['toc_url'] = tocUrl
                v['head_content'] = head_content
                v['ebook_content'] = ebook_content
                v['css_link'] = cssLink
                v['toc'] = toc_as_html
                v['first_content_page_link'] = firstContentPageLink
                t = pystache.render(template_html, v)
                # write html to file
                with open(path, 'wb') as f:
                    f.write(t.encode('utf-8'))
                item.unload_data_from_memory(memory=path)

        zfile = zipfile.ZipFile(output_path, 'w')
        zfile.add_dir(output_dir, basename(output_dir))
        zfile.write(output_file, basename(output_file), zipfile.ZIP_DEFLATED)

        if opts.extract_to:
            if os.path.exists(opts.extract_to):
                shutil.rmtree(opts.extract_to)
            os.makedirs(opts.extract_to)
            zfile.extractall(opts.extract_to)
            self.log('Zip file extracted to', opts.extract_to)

        zfile.close()

        # cleanup temp dir
        shutil.rmtree(tempdir)


def find_tests() -> unittest.TestSuite:
    import unittest

    from lxml import etree

    from calibre.utils.xml_parse import safe_xml_fromstring

    def body_content(html: str) -> str:
        root = safe_xml_fromstring(f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body>{html}</body></html>')
        body = root.xpath('//h:body', namespaces={'h': 'http://www.w3.org/1999/xhtml'})[0]
        return strip_outer_tag(etree.tostring(body, pretty_print=True, encoding='unicode'), 'body')

    class HTMLOutputTest(unittest.TestCase):
        def test_html_output_links(self) -> None:
            from optparse import Values
            from tempfile import TemporaryDirectory
            from zipfile import ZipFile

            from calibre.ebooks.conversion.plugins.html_input import HTMLInput
            from calibre.ebooks.oeb.base import XHTML_MIME, OEBBook
            from calibre.utils.logging import default_log

            book = OEBBook(default_log)
            book.metadata.add('title', 'Book')
            markup = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body><p id="start">A</p></body></html>'
            for i, chapter in enumerate(('text/ch%201.xhtml', 'ch%232.xhtml')):
                book.spine.add(book.manifest.add(f'c{i}', chapter, XHTML_MIME, data=safe_xml_fromstring(markup)))
                book.toc.add(f'Chapter {i}', chapter + '#start')
            opts = Values({'template_html_index': None, 'template_html': None, 'template_css': None, 'extract_to': None})
            with TemporaryDirectory() as tdir:
                path = os.path.join(tdir, 'Book #1%20.zip')
                HTMLOutput(None).convert(book, path, HTMLInput(None), opts, default_log)
                with ZipFile(path) as z:
                    index = z.read('Book #1%20.html')
                    first = z.read('Book #1%20_files/text/ch 1.xhtml')
                    second = z.read('Book #1%20_files/ch#2.xhtml')
            self.assertIn(b'href="Book%20%231%2520_files/text/ch%201.xhtml#start"', index)
            self.assertIn(b'href="Book%20%231%2520_files/text/ch%201.xhtml"', index)
            self.assertIn(b'href="Book%20%231%2520_files/calibreHtmlOutBasicCss.css"', index)
            self.assertIn(b'href="../../Book%20%231%2520.html"', first)
            self.assertIn(b'href="../ch%232.xhtml"', first)
            self.assertIn(b'href="text/ch%201.xhtml"', second)

        def test_strip_body(self) -> None:
            # text directly in the body is serialized on a single line
            ans = body_content('First marker <b>middle</b> last marker.')
            self.assertEqual(ans.strip(), 'First marker <b>middle</b> last marker.')
            ans = body_content('<h1>H one</h1><p>Para one</p><h2>H two</h2><p>Para two</p>')
            for x in ('<h1>H one</h1>', '<p>Para one</p>', '<h2>H two</h2>', '<p>Para two</p>'):
                self.assertIn(x, ans)
            self.assertNotIn('body', ans)
            self.assertEqual(body_content('').strip(), '')

    return unittest.defaultTestLoader.loadTestsFromTestCase(HTMLOutputTest)
