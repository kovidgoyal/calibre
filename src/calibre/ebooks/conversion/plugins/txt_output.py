# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

import os
import shutil
from typing import TYPE_CHECKING

from calibre.customize.conversion import InputFormatPlugin, OptionRecommendation, OutputFormatPlugin
from calibre.ptempfile import TemporaryDirectory, TemporaryFile
from calibre.utils import StreamOrPath
from calibre.utils.localization import _

if TYPE_CHECKING:
    from optparse import Values

    from calibre.ebooks.oeb.base import Manifest, OEBBook
    from calibre.ebooks.oeb.stylizer import Stylizer
    from calibre.utils.logging import Log

NEWLINE_TYPES = ['system', 'unix', 'old_mac', 'windows']


class TXTOutput(OutputFormatPlugin):
    name = 'TXT Output'
    author = 'John Schember'
    file_type = 'txt'
    commit_name = 'txt_output'
    ui_data = {
        'newline_types': NEWLINE_TYPES,
        'formatting_types': {
            'plain': _('Plain text'),
            'markdown': _('Markdown formatted text'),
            'textile': _('Textile formatted text'),
        },
    }

    options = {
        OptionRecommendation(
            name='newline',
            recommended_value='system',
            level=OptionRecommendation.LOW,
            short_switch='n',
            choices=NEWLINE_TYPES,
            help=_(
                "Type of newline to use. Options are %s. Default is 'system'. "
                "Use 'old_mac' for compatibility with Mac OS 9 and earlier. "
                "For macOS use 'unix'. 'system' will default to the newline "
                'type used by this OS.'
            )
            % sorted(NEWLINE_TYPES),
        ),
        OptionRecommendation(
            name='txt_output_encoding',
            recommended_value='utf-8',
            level=OptionRecommendation.LOW,
            help=_(
                'Specify the character encoding of the output document. The default is utf-8.'
                ' Note that calibre always reads TXTZ files as utf-8, so use the default for TXTZ'
                ' files that you want to convert with calibre.'
            ),
        ),
        OptionRecommendation(
            name='inline_toc',
            recommended_value=False,
            level=OptionRecommendation.LOW,
            help=_('Add Table of Contents to beginning of the book. Only works with plain formatting, it is ignored for Markdown and Textile.'),
        ),
        OptionRecommendation(
            name='max_line_length',
            recommended_value=0,
            level=OptionRecommendation.LOW,
            help=_(
                'The maximum number of characters per line. This splits on '
                'the first space before the specified value. If no space is found '
                'the line will be broken at the space after and will exceed the '
                'specified value. Also, there is a minimum of 25 characters. '
                'Use 0 to disable line splitting. Only applies to plain formatting,'
                ' it is ignored for Markdown and Textile formatting.'
            ),
        ),
        OptionRecommendation(
            name='force_max_line_length',
            recommended_value=False,
            level=OptionRecommendation.LOW,
            help=_(
                'Force splitting on the max-line-length value when no space is present. Also allows max-line-length to be below the minimum.'
                ' Only applies to plain formatting, it is ignored for Markdown and Textile formatting.'
            ),
        ),
        OptionRecommendation(
            name='txt_output_formatting',
            recommended_value='plain',
            choices=list(ui_data['formatting_types']),
            help=_('Formatting used within the document.\n* plain: {plain}\n* markdown: {markdown}\n* textile: {textile}').format(
                **ui_data['formatting_types']
            ),
        ),
        OptionRecommendation(
            name='keep_links',
            recommended_value=False,
            level=OptionRecommendation.LOW,
            help=_(
                'Do not remove links within the document. This is only '
                'useful with Markdown or Textile output '
                'because links are always removed with plain text output.'
                ' With Markdown formatting, only links to external URLs and email addresses'
                ' are kept, as links to locations inside the document cannot be preserved.'
            ),
        ),
        OptionRecommendation(
            name='keep_image_references',
            recommended_value=False,
            level=OptionRecommendation.LOW,
            help=_(
                'Keep image references in Markdown or Textile output. For example, Markdown'
                ' output can include a reference to an embedded image. Use TXTZ output to'
                ' package the image files with the text. Plain text does not support image references.'
            ),
        ),
        OptionRecommendation(
            name='use_alt_text_for_images',
            recommended_value=False,
            level=OptionRecommendation.LOW,
            help=_(
                'Replace images with the text from the alt attribute, if any. With Markdown or Textile output,'
                ' this is ignored if the option to keep image references is specified. With plain text output,'
                ' which does not support image references, it always applies.'
            ),
        ),
        OptionRecommendation(
            name='keep_color',
            recommended_value=False,
            level=OptionRecommendation.LOW,
            help=_(
                'Do not remove font color from output. This is only useful when '
                'TXT output formatting is set to textile. Textile is the only '
                'formatting that supports setting font color. If this option is '
                'not specified font color will not be set and default to the '
                'color displayed by the reader (generally this is black).'
            ),
        ),
    }

    def specialize_css_for_output(self, log: Log, opts: Values, item: Manifest.Item, stylizer: Stylizer) -> None:
        from lxml import etree

        from calibre.ebooks.txt.mathml import replace_math_with_text

        root = item.data
        assert isinstance(root, etree._Element)  # only called for (X)HTML documents
        # Done here as the CSS of MathML elements is lost when the CSS is flattened
        replace_math_with_text(root, stylizer)

    def convert(self, oeb_book: OEBBook, output: str, input_plugin: InputFormatPlugin, opts: Values, log: Log) -> None:
        output_path = output
        from calibre.ebooks.txt.newlines import TxtNewlines, specified_newlines
        from calibre.ebooks.txt.txtml import TXTMLizer
        from calibre.utils.cleantext import clean_ascii_chars

        if opts.txt_output_formatting.lower() == 'markdown':
            from calibre.ebooks.txt.markdownml import MarkdownMLizer

            self.writer = MarkdownMLizer(log)
        elif opts.txt_output_formatting.lower() == 'textile':
            from calibre.ebooks.txt.textileml import TextileMLizer

            self.writer = TextileMLizer(log)
        else:
            self.writer = TXTMLizer(log)

        txt = self.writer.extract_content(oeb_book, opts)
        txt = clean_ascii_chars(txt)

        log.debug('\tReplacing newlines with selected type...')
        txt = specified_newlines(TxtNewlines(opts.newline).newline, txt)

        with StreamOrPath(output_path, 'wb', makedirs=True) as out_stream:
            out_stream.seek(0)
            out_stream.truncate()
            out_stream.write(txt.encode(opts.txt_output_encoding, 'replace'))


class TXTZOutput(TXTOutput):
    name = 'TXTZ Output'
    author = 'John Schember'
    file_type = 'txtz'

    def convert(self, oeb_book: OEBBook, output: str, input_plugin: InputFormatPlugin, opts: Values, log: Log) -> None:
        output_path = output
        from calibre.ebooks.oeb.base import OEB_IMAGES, xml2str
        from calibre.utils.zipfile import ZipFile

        can_reference_images = opts.txt_output_formatting.lower() in ('markdown', 'textile')
        can_reference_images = can_reference_images and opts.keep_image_references

        with TemporaryDirectory('_txtz_output') as tdir:
            # TXT
            txt_name = 'index.txt'
            if opts.txt_output_formatting.lower() == 'textile':
                txt_name = 'index.text'
            with TemporaryFile(txt_name) as tf:
                TXTOutput.convert(self, oeb_book, tf, input_plugin, opts, log)
                shutil.copy(tf, os.path.join(tdir, txt_name))

            # Images
            try:
                cover_href = oeb_book.guide[oeb_book.metadata.cover[0].term].href
            except Exception:
                cover_href = None
            cover_relhref = None
            for item in oeb_book.manifest:
                if item.media_type in OEB_IMAGES:
                    if hasattr(self.writer, 'images'):
                        path = os.path.join(tdir, 'images')
                        writer_images = getattr(self.writer, 'images')
                        if item.href in writer_images:
                            href = writer_images[item.href]
                        else:
                            continue
                    else:
                        path = os.path.join(tdir, os.path.dirname(item.href))
                        href = os.path.basename(item.href)
                    ipath = os.path.join(path, href)
                    is_cover = item.href == cover_href
                    if can_reference_images or is_cover:
                        os.makedirs(path, exist_ok=True)
                        with open(ipath, 'wb') as imgf:
                            # SVG images have parsed data, so serialize them
                            imgf.write(item.bytes_representation)
                    if is_cover:
                        cover_relhref = os.path.relpath(ipath, tdir).replace(os.sep, '/')

            # Metadata
            with open(os.path.join(tdir, 'metadata.opf'), 'wb') as mdataf:
                root = oeb_book.metadata.to_opf1()
                elem = root.makeelement('text-formatting')
                elem.text = opts.txt_output_formatting
                root.append(elem)
                if cover_relhref:
                    elem = root.makeelement('cover-relpath-from-base')
                    elem.text = cover_relhref
                    root.append(elem)
                mdataf.write(xml2str(root, pretty_print=True))

            txtz = ZipFile(output_path, 'w')
            txtz.add_dir(tdir)
