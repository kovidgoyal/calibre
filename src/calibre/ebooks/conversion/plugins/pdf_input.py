# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

import os
import shutil
from typing import IO, TYPE_CHECKING

from calibre import CurrentDir
from calibre.customize.conversion import InputFormatPlugin, OptionRecommendation
from calibre.ebooks.conversion.plugins.comic_input import ComicInput
from calibre.ptempfile import PersistentTemporaryDirectory
from calibre.utils.localization import _
from polyglot.builtins import as_bytes

if TYPE_CHECKING:
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.metadata.toc import TOC
    from calibre.utils.logging import Log

ENGINES = 'calibre', 'pdftohtml', 'images'


class PDFPagesInput(ComicInput):
    """
    Used by the images engine of PDF Input. Treats a PDF as a comic, by
    rendering its pages as images instead of extracting images from an archive.
    Not a plugin that is registered with calibre.
    """

    name = 'PDF Pages Input'
    file_types = {'pdf'}
    # Only those recommendations of Comic Input that are needed for the pages
    # to fill the screen, as in the PDF
    recommendations = {
        ('margin_left', 0, OptionRecommendation.HIGH),
        ('margin_top', 0, OptionRecommendation.HIGH),
        ('margin_right', 0, OptionRecommendation.HIGH),
        ('margin_bottom', 0, OptionRecommendation.HIGH),
        ('dont_split_on_pagebreaks', True, OptionRecommendation.HIGH),
        ('disable_font_rescaling', True, OptionRecommendation.HIGH),
        # The Table of Contents is created from the outline of the PDF
        ('use_auto_toc', False, OptionRecommendation.HIGH),
        # The pages are rendered in parallel, so the order of their files in time is not the order of the pages
        ('no_sort', False, OptionRecommendation.HIGH),
    }
    outline: _Element | None = None

    def extract_pages(self, comic: str) -> str:
        from calibre.ebooks.metadata.pdf import render_all_pages
        from calibre.ebooks.pdf.pdftohtml import read_outline

        tdir = PersistentTemporaryDirectory('_pdf_pages')
        # As in pdftohtml(), use a copy and relative paths, as there is no
        # safe way to pass non-ASCII paths to the poppler tools
        shutil.copyfile(comic, os.path.join(tdir, 'src.pdf'))
        with CurrentDir(tdir):
            render_all_pages('src.pdf', '.', prefix='page', scale_to=self.opts.pdf_image_size)
            self.outline = read_outline('src.pdf')
            os.remove('src.pdf')
        return tdir

    def read_metadata(self, stream: IO[bytes]) -> Metadata:
        from calibre.customize.ui import quick_metadata
        from calibre.ebooks.metadata.meta import get_metadata

        # Quick metadata does not render the first page as a cover, which is not used
        with quick_metadata:
            return get_metadata(stream, 'pdf')

    def add_pages_to_toc(self, toc: TOC, page_hrefs: list[str]) -> None:
        if self.outline is not None and self.add_outline_to_toc(self.outline, toc, page_hrefs):
            return
        super().add_pages_to_toc(toc, page_hrefs)

    def add_outline_to_toc(self, outline: _Element, toc: TOC, page_hrefs: list[str]) -> bool:
        """Add the entries of the outline of the PDF, as output by pdftohtml, to toc. Return False if there are none."""
        play_order = 0

        def process_node(node: _Element, parent: TOC) -> None:
            nonlocal play_order
            last: TOC | None = None
            for child in node.iterchildren('*'):
                if child.tag == 'outline':
                    process_node(child, parent if last is None else last)
                    continue
                title = ' '.join((child.text or '').split())
                if not title:
                    continue
                page = child.get('page') or '1'
                if not page.isdigit() or not 0 < int(page) <= len(page_hrefs):
                    self.log.warning(f'PDF outline entry {title!r} links to page {page} which does not exist, ignoring it')
                    continue
                last = parent.add_item(page_hrefs[int(page) - 1], None, title, play_order=play_order)
                play_order += 1

        process_node(outline, toc)
        return play_order > 0


class PDFInput(InputFormatPlugin):
    name = 'PDF Input'
    author = 'Kovid Goyal and John Schember and Alan Pettigrew'
    description = _('Convert PDF files to HTML')
    file_types = {'pdf'}
    commit_name = 'pdf_input'
    pages_input: PDFPagesInput | None = None

    options = {
        OptionRecommendation(name='no_images', recommended_value=False, help=_('Do not extract images from the document')),
        OptionRecommendation(
            name='unwrap_factor',
            recommended_value=0.45,
            help=_(
                'Scale used to determine the length at which a line should '
                'be unwrapped. Valid values are a decimal between 0 and 1. '
                'With the calibre engine, it is a fraction of the page width, or of '
                'the column width on pages split into columns, a line must be longer than '
                'this to be joined to the next line. With the pdftohtml engine, it is '
                'a position in the distribution of line lengths, with 0.5 being the median. '
                'The default is 0.45. Lower it to unwrap shorter lines.'
            ),
        ),
        OptionRecommendation(
            name='pdf_engine',
            recommended_value='calibre',
            choices=ENGINES,
            help=_(
                'The PDF engine to use, the "calibre" engine is recommended as it has automatic header and footer removal.'
                ' The "images" engine does not extract any text, instead it turns every page into an image, as it looks in the PDF.'
                ' Use it for scanned books that have no text, or whose layout should not change. Choices: {}'
            ).format(', '.join(ENGINES)),
        ),
        OptionRecommendation(
            name='pdf_image_size',
            recommended_value=1600,
            help=_(
                'The size, in pixels, of the longer side of the images of the pages.'
                ' Zero means that the size of the images depends on the size of the pages in the PDF, at 150 pixels per inch.'
                ' Works only with the images engine. Default: %default'
            ),
        ),
        OptionRecommendation(
            name='pdf_header_skip',
            recommended_value=-1,
            help=_(
                'Skip text whose top edge is above the specified position, in pixels, measured from the top of a page.'
                ' Images are not removed.'
                ' Negative numbers mean auto-detect and remove headers, zero means do not remove headers and positive numbers'
                ' mean remove headers that appear above that many pixels from the top of the page. Works only'
                ' with the new PDF engine.'
            ),
        ),
        OptionRecommendation(
            name='pdf_footer_skip',
            recommended_value=-1,
            help=_(
                'Skip text whose top edge is below the specified vertical position, in pixels, measured from the top of a page.'
                ' Images are not removed.'
                ' Negative numbers mean auto-detect and remove footers, zero means do not remove footers and positive numbers'
                ' mean remove footers that start below that many pixels from the top of the page. Works only'
                ' with the calibre PDF engine.'
            ),
        ),
        OptionRecommendation(
            name='pdf_header_regex',
            recommended_value='',
            help=_(
                'Regular expression to remove lines at the top of a page. '
                'This tests the first line of a page. If it matches and is removed, the next line '
                'is also tested, so up to two lines at the top of a page can be removed. '
                'Works only with the calibre PDF engine.'
            ),
        ),
        OptionRecommendation(
            name='pdf_footer_regex',
            recommended_value='',
            help=_(
                'Regular expression to remove lines at the bottom of a page. '
                'This tests the last line of a page. If it matches and is removed, the previous line '
                'is also tested, so up to two lines at the bottom of a page can be removed. '
                'Works only with the calibre PDF engine.'
            ),
        ),
    }

    def convert(self, stream: IO[bytes], options: Values, file_ext: str, log: Log, accelerators: dict[str, str]) -> str:
        from calibre.ebooks.metadata.opf2 import OPFCreator
        from calibre.ebooks.pdf.pdftohtml import pdftohtml

        self.opts, self.log = options, log
        # Plugin instances are re-used, so this must be set for every conversion
        self.is_image_collection = options.pdf_engine == 'images'
        self.pages_input = None
        if self.is_image_collection:
            return self.convert_pages_to_images(stream, options, file_ext, log, accelerators)
        log.debug('Converting file to html...')
        # The main html file will be named index.html
        if options.pdf_engine == 'calibre':
            from calibre.ebooks.pdf.reflow import PDFDocument
            from calibre.utils.cleantext import clean_ascii_chars

            pdftohtml(os.getcwd(), stream.name, self.opts.no_images, as_xml=True)
            with open('index.xml', 'rb') as f:
                xml = clean_ascii_chars(f.read())
            PDFDocument(xml, self.opts, self.log, stream.name)
        else:
            pdftohtml(os.getcwd(), stream.name, options.no_images)

        from calibre.ebooks.metadata.meta import get_metadata

        log.debug('Retrieving document metadata...')
        mi = get_metadata(stream, 'pdf')
        opf = OPFCreator(os.getcwd(), mi)

        manifest = [('index.html', None)]

        images = os.listdir(os.getcwd())
        images.remove('index.html')
        for i in images:
            manifest.append((i, None))
        log.debug('Generating manifest...')
        opf.create_manifest(manifest)

        opf.create_spine(['index.html'])
        log.debug('Rendering manifest...')
        with open('metadata.opf', 'wb') as opffile:
            opf.render(opffile)
        if os.path.exists('toc.ncx'):
            assert opf.manifest is not None  # created by create_manifest() above
            ncxid = opf.manifest.id_for_path('toc.ncx')
            if ncxid:
                with open('metadata.opf', 'r+b') as f:
                    raw = f.read().replace(b'<spine', b'<spine toc="%s"' % as_bytes(ncxid))
                    f.seek(0)
                    f.write(raw)

        return os.path.join(os.getcwd(), 'metadata.opf')

    def convert_pages_to_images(self, stream: IO[bytes], options: Values, file_ext: str, log: Log, accelerators: dict[str, str]) -> str:
        if options.pdf_image_size < 0:
            raise ValueError(f'The page image size must be zero or a positive number of pixels, not: {options.pdf_image_size}')
        log.debug('Converting the pages of the PDF to images...')
        # Use a new instance as, unlike the Comic Input plugin, it is not shared
        self.pages_input = pages_input = PDFPagesInput(self.plugin_path)
        pages_input.report_progress = self.report_progress
        pages_input.for_viewer = self.for_viewer
        for opt in pages_input.options:
            if not hasattr(options, opt.option.name):
                setattr(options, opt.option.name, opt.recommended_value)
        log.debug('Not processing the page images, so that they look as they do in the PDF')
        options.no_process = True
        # The recommendations of a plugin apply to all its conversions, but
        # these must apply only when using this engine. As they have level
        # HIGH, they override the values set by the user.
        for name, val, level in sorted(pages_input.recommendations):
            if hasattr(options, name):
                if getattr(options, name) != val:
                    log.info(f'The images engine sets {name} to {val!r} instead of {getattr(options, name)!r}')
                setattr(options, name, val)
        return pages_input.convert(stream, options, file_ext, log, accelerators)

    def get_images(self) -> list[str]:
        if self.is_image_collection:
            if self.pages_input is None:
                raise ValueError('No PDF has been converted with the images engine')
            return self.pages_input.get_images()
        return super().get_images()
