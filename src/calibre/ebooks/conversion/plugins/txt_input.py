# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

import os
from typing import IO, TYPE_CHECKING, cast

from calibre import walk, xml_replace_entities
from calibre.customize.conversion import InputFormatPlugin, OptionRecommendation
from calibre.ebooks.conversion.plugins.archive_input import archive_file_data
from calibre.ebooks.txt.encoding import decode_txt, detect_txt_encoding
from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from calibre.ebooks.oeb.base import OEBBook
    from calibre.utils.logging import Log

MD_EXTENSIONS = {
    'abbr': _('Abbreviations'),
    'admonition': _('Support admonitions'),
    'attr_list': _('Add attribute to HTML tags'),
    'codehilite': _('Add code highlighting via Pygments'),
    'def_list': _('Definition lists'),
    'extra': _('Enables various common extensions'),
    'fenced_code': _('Alternative code block syntax'),
    'footnotes': _('Footnotes'),
    'legacy_attrs': _('Use legacy element attributes'),
    'legacy_em': _('Use legacy underscore handling for connected words'),
    'meta': _('Metadata in the document'),
    'nl2br': _('Treat newlines as hard breaks'),
    'sane_lists': _('Do not allow mixing list types'),
    'smarty': _("Use Markdown's internal smartypants parser"),
    'tables': _('Support tables'),
    'toc': _('Generate a table of contents'),
    'wikilinks': _('Wiki style links'),
}

TXTZ_FORMATTING_FOR_EXTENSION = {'md': 'markdown', 'markdown': 'markdown', 'textile': 'textile'}


def txtz_file_ext(path: str) -> str:
    return os.path.splitext(path)[1].lower().lstrip('.')


def txtz_formatting_for_extension(file_ext: str) -> str | None:
    return TXTZ_FORMATTING_FOR_EXTENSION.get(file_ext.lower().lstrip('.'))


class TXTInput(InputFormatPlugin):
    name = 'TXT Input'
    author = 'John Schember'
    description = _('Convert TXT files to HTML')
    file_types = {'txt', 'txtz', 'text', 'md', 'textile', 'markdown'}
    commit_name = 'txt_input'
    ui_data = {
        'md_extensions': MD_EXTENSIONS,
        'paragraph_types': {
            'auto': _('Try to auto detect paragraph type'),
            'block': _('Treat a blank line as a paragraph break'),
            'single': _('Assume every line is a paragraph'),
            'print': _('Assume every line starting with 2+ spaces or a tab starts a paragraph'),
            'unformatted': _('Most lines have hard line breaks, few/no blank lines or indents'),
            'off': _("Don't modify the paragraph structure"),
        },
        'formatting_types': {
            'auto': _('Automatically decide which formatting processor to use'),
            'plain': _('No formatting'),
            'heuristic': _('Use heuristics to determine chapter headings, italics, etc.'),
            'textile': _('Use the Textile markup language'),
            'markdown': _('Use the Markdown markup language'),
        },
    }

    options = {
        OptionRecommendation(
            name='formatting_type',
            recommended_value='auto',
            choices=list(ui_data['formatting_types']),
            help=_(
                'Formatting used within the document.\n'
                '* auto: {auto}\n'
                '* plain: {plain}\n'
                '* heuristic: {heuristic}\n'
                '* textile: {textile}\n'
                '* markdown: {markdown}\n'
                'Note that for input files with the extensions .md, .markdown and .textile, '
                'the formatting type associated with the extension is always used, regardless of this setting. '
                'To treat such a file as plain text, rename it to have the .txt extension.\n'
                'To learn more about Markdown see {url}'
            ).format(url='https://daringfireball.net/projects/markdown/', **ui_data['formatting_types']),
        ),
        OptionRecommendation(
            name='paragraph_type',
            recommended_value='auto',
            choices=list(ui_data['paragraph_types']),
            help=_(
                'Paragraph structure to assume. The value of "off" is useful for formatted documents such as Markdown or Textile. '
                'Choices are:\n'
                '* auto: {auto}\n'
                '* block: {block}\n'
                '* single: {single}\n'
                '* print:  {print}\n'
                '* unformatted: {unformatted}\n'
                '* off: {off}'
            ).format(**ui_data['paragraph_types']),
        ),
        OptionRecommendation(
            name='preserve_spaces',
            recommended_value=False,
            help=_(
                'Normally extra spaces are condensed into a single space. With this option all spaces will be displayed.'
                ' Do not use this with Markdown that has indented code blocks, as they will no longer be recognized as code.'
            ),
        ),
        OptionRecommendation(
            name='txt_in_remove_indents',
            recommended_value=False,
            help=_('Normally extra space at the beginning of lines is retained. With this option they will be removed.'),
        ),
        OptionRecommendation(
            name='markdown_extensions',
            recommended_value='footnotes, tables, toc',
            help=_(
                'Enable extensions to Markdown syntax. Extensions are formatting that is not part '
                'of the standard Markdown format. The extensions enabled by default: %default.\n'
                'The meta extension is always enabled, to read book metadata such as the title and authors'
                ' from the start of the document. If your document starts with a line such as'
                ' "Note: Read this first", put a blank line before it to keep it in the text of the book.\n'
                'To learn more about Markdown extensions, see {}\n'
                'This should be a comma separated list of extensions to enable:\n'
            ).format('https://python-markdown.github.io/extensions/')
            + '\n'.join(f'* {k}: {MD_EXTENSIONS[k]}' for k in sorted(MD_EXTENSIONS)),
        ),
    }

    def shift_file(self, fname: str, data: bytes) -> str:
        name, ext = os.path.splitext(fname)
        candidate = os.path.join(self.output_dir, fname)
        c = 0
        while os.path.exists(candidate):
            c += 1
            candidate = os.path.join(self.output_dir, f'{name}-{c}{ext}')
        ans = candidate
        with open(ans, 'wb') as f:
            f.write(data)
        return f.name

    def fix_resources(self, html: str, base_dir: str) -> str:
        from html5_parser import parse

        root = parse(html)
        changed = False
        base_dir = os.path.normcase(os.path.abspath(base_dir)) + os.sep
        for img in root.xpath('//img[@src]'):
            src = img.get('src')
            prefix = src.split(':', 1)[0].lower()
            if src and prefix not in ('file', 'http', 'https', 'ftp') and not os.path.isabs(src):
                src = os.path.abspath(os.path.join(base_dir, src))
                if os.path.normcase(src).startswith(base_dir) and os.path.isfile(src) and os.access(src, os.R_OK):
                    with open(src, 'rb') as f:
                        data = f.read()
                    f = self.shift_file(os.path.basename(src), data)
                    changed = True
                    img.set('src', os.path.basename(f))
        if changed:
            from lxml import etree

            html = etree.tostring(root, encoding='unicode')
        return html

    def convert(self, stream: IO[bytes], options: Values, file_ext: str, log: Log, accelerators: dict[str, str]) -> OEBBook:
        from calibre.ebooks.conversion.preprocess import Dehyphenator, DocAnalysis
        from calibre.ebooks.txt.processor import (
            block_to_single_line,
            convert_basic,
            convert_markdown_with_metadata,
            convert_textile,
            detect_formatting_type,
            detect_paragraph_type,
            normalize_line_endings,
            preserve_spaces,
            remove_indents,
            separate_hard_scene_breaks,
            separate_paragraphs_print_formatted,
            separate_paragraphs_single_line,
        )
        from calibre.utils.zipfile import ZipFile

        self.log = log
        txt = b''
        log.debug('Reading text from file...')
        length = 0
        base_dir = self.output_dir = os.getcwd()
        cover_path = None
        archive_mi = None

        # Extract content from zip archive.
        if file_ext == 'txtz':
            options.input_encoding = 'utf-8'
            zf = ZipFile(stream)
            zf.extractall('.')
            # Read this now as file_ext is changed to that of the text below
            if any(x.lower().endswith('.opf') for x in os.listdir('.')):
                from calibre.customize.ui import get_file_type_metadata

                archive_mi = get_file_type_metadata(stream, 'txtz')

            for x in walk('.'):
                ext = txtz_file_ext(x)
                if ext in {'txt', 'text', 'textile', 'md', 'markdown'}:
                    file_ext = ext
                    with open(x, 'rb') as tf:
                        txt += tf.read() + b'\n\n'
            # The extension can be in any case, prefer the lowercase one
            opf_names = sorted((x for x in os.listdir('.') if x.lower() == 'metadata.opf'), key=lambda x: x != 'metadata.opf')
            if opf_names:
                from calibre.utils.xml_parse import safe_xml_fromstring

                with open(opf_names[0], 'rb') as mf:
                    raw = mf.read()
                try:
                    root = safe_xml_fromstring(raw)
                except Exception:
                    pass
                else:
                    txt_formatting = root.find('text-formatting')
                    if txt_formatting is not None and txt_formatting.text:
                        txt_formatting = txt_formatting.text.strip()
                        if txt_formatting in ('plain', 'textile', 'markdown') and options.formatting_type == 'auto':
                            log.info(f'Using metadata from TXTZ archive to set text formatting type to: {txt_formatting}')
                            options.formatting_type = txt_formatting
                            if txt_formatting != 'plain':
                                options.paragraph_type = 'off'
                    crelpath = root.find('cover-relpath-from-base')
                    if crelpath is not None and crelpath.text:
                        cover_path = crelpath.text

            if options.formatting_type == 'auto':
                formatting_type = txtz_formatting_for_extension(file_ext)
                if formatting_type:
                    options.formatting_type = formatting_type
                    options.paragraph_type = 'off'
        else:
            if getattr(stream, 'name', None):
                base_dir = os.path.dirname(stream.name)
            txt = stream.read()
            if file_ext in {'md', 'textile', 'markdown'}:
                options.formatting_type = {'md': 'markdown'}.get(file_ext, file_ext)
                log.info(f'File extension indicates particular formatting. Forcing formatting type to: {options.formatting_type}')
                options.paragraph_type = 'off'

        # Get the encoding of the document.
        if options.input_encoding:
            ienc = options.input_encoding
            log.debug(f'Using user specified input encoding of {ienc}')
        else:
            ienc = detect_txt_encoding(txt)
            log.debug(f'Detected input encoding as {ienc}')
        if not ienc or ienc == 'ascii':
            ienc = 'utf-8'
            log.debug(f'No input encoding specified and could not auto detect using {ienc}')
        txt = decode_txt(txt, ienc, autodetected=not options.input_encoding)

        # Normalize line endings and replace entities
        original_txt = normalize_line_endings(txt)
        txt = normalize_line_endings(xml_replace_entities(txt))

        # Determine the paragraph type of the document.
        if options.paragraph_type == 'auto':
            options.paragraph_type = detect_paragraph_type(txt)
            if options.paragraph_type == 'unknown':
                log.debug('Could not reliably determine paragraph type using block')
                options.paragraph_type = 'block'
            else:
                log.debug(f'Auto detected paragraph type as {options.paragraph_type}')

        # Detect formatting
        if options.formatting_type == 'auto':
            options.formatting_type = detect_formatting_type(txt)
            log.debug(f'Auto detected formatting as {options.formatting_type}')

        if options.formatting_type == 'markdown':
            # Markdown handles entities itself, and they are literal text in code
            txt = original_txt

        if options.formatting_type == 'heuristic':
            options.enable_heuristics = True
            options.unwrap_lines = False
            options.smarten_punctuation = True

        # Reformat paragraphs to block formatting based on the detected type.
        # We don't check for block because the processor assumes block.
        # single and print at transformed to block for processing.
        if options.paragraph_type == 'single':
            txt = separate_paragraphs_single_line(txt)
        elif options.paragraph_type == 'print':
            txt = separate_hard_scene_breaks(txt)
            txt = separate_paragraphs_print_formatted(txt)
            txt = block_to_single_line(txt)
        elif options.paragraph_type == 'unformatted':
            from calibre.ebooks.conversion.utils import HeuristicProcessor

            # unwrap lines based on punctuation
            docanalysis = DocAnalysis('txt', txt)
            length = docanalysis.line_length(0.5)
            preprocessor = HeuristicProcessor(options, log=getattr(self, 'log', None))
            txt = preprocessor.punctuation_unwrap(length, txt, 'txt')
            txt = separate_paragraphs_single_line(txt)
        elif options.paragraph_type == 'block':
            txt = separate_hard_scene_breaks(txt)
            txt = block_to_single_line(txt)

        if getattr(options, 'enable_heuristics', False) and getattr(options, 'dehyphenate', False):
            docanalysis = DocAnalysis('txt', txt)
            if not length:
                length = docanalysis.line_length(0.5)
            dehyphenator = Dehyphenator(options.verbose, log=self.log)
            txt = dehyphenator(txt, 'txt', length)

        # User requested transformation on the text.
        if options.txt_in_remove_indents:
            txt = remove_indents(txt)

        # Preserve spaces will replace multiple spaces to a space
        # followed by the &nbsp; entity.
        if options.preserve_spaces:
            txt = preserve_spaces(txt)

        # Process the text using the appropriate text processor.
        self.shifted_files = []
        try:
            html = ''
            input_mi = None
            if options.formatting_type == 'markdown':
                log.debug('Running text through markdown conversion...')
                try:
                    input_mi, html = convert_markdown_with_metadata(txt, extensions=[x.strip() for x in options.markdown_extensions.split(',') if x.strip()])
                except RuntimeError:
                    raise ValueError(
                        'This txt file has malformed markup, it cannot be converted by calibre. See https://daringfireball.net/projects/markdown/syntax'
                    )
                html = self.fix_resources(html, base_dir)
            elif options.formatting_type == 'textile':
                log.debug('Running text through textile conversion...')
                html = convert_textile(txt)
                html = self.fix_resources(html, base_dir)
            else:
                log.debug('Running text through basic conversion...')
                flow_size = getattr(options, 'flow_size', 0)
                html = convert_basic(txt, epub_split_size_kb=flow_size, smarten_punctuation=getattr(options, 'smarten_punctuation', False))

            # Run the HTMLized text through the html processing plugin.
            from calibre.customize.ui import plugin_for_input_format

            html_input = plugin_for_input_format('html')
            assert html_input is not None
            for opt in html_input.options:
                setattr(options, opt.option.name, opt.recommended_value)
            options.input_encoding = 'utf-8'
            htmlfile = self.shift_file('index.html', html.encode('utf-8'))
            odi = options.debug_pipeline
            options.debug_pipeline = None
            # Generate oeb from html conversion.
            with open(htmlfile, 'rb') as f:
                oeb = html_input.convert(f, options, 'html', log, {})
                assert oeb is not None and not isinstance(oeb, str)  # HTML input returns an OEBBook
            options.debug_pipeline = odi
        finally:
            for x in self.shifted_files:
                os.remove(x)

        # Set metadata from file.
        if archive_mi is not None:
            # The OPF in the archive takes precedence over metadata in the text
            if input_mi is None:
                input_mi = archive_mi
            else:
                input_mi.smart_update(archive_mi)
        elif input_mi is None:
            from calibre.customize.ui import get_file_type_metadata

            input_mi = get_file_type_metadata(stream, file_ext)
        from calibre import guess_type
        from calibre.ebooks.oeb.transforms.metadata import meta_info_to_oeb_metadata

        meta_info_to_oeb_metadata(input_mi, oeb.metadata, log)
        self.html_postprocess_title = input_mi.title
        if cover_path:
            cover_data = archive_file_data(base_dir, cover_path)
            if cover_data is not None:
                cover_name, cdata = cover_data
                id, href = oeb.manifest.generate('cover', cover_name)
                oeb.manifest.add(id, href, cast('str', guess_type(cover_name)[0]), data=cdata)
                oeb.guide.add('cover', 'Cover', href)

        return oeb

    def postprocess_book(self, oeb: OEBBook, opts: Values, log: Log) -> None:
        from lxml import etree

        for item in oeb.spine:
            root = item.data
            if isinstance(root, etree._Element):
                for title in root.xpath('//*[local-name()="title"]'):
                    if title.text == _('Unknown'):
                        title.text = self.html_postprocess_title


def find_tests() -> unittest.TestSuite:
    import unittest

    class TXTInputTest(unittest.TestCase):
        def test_detect_textile_images(self) -> None:
            from calibre.ebooks.txt.processor import detect_formatting_type

            for text, expected in (
                ('"Run!!!" she cried.', 'heuristic'),
                ('What!?! No!No!', 'heuristic'),
                ('你好!我是小明!', 'heuristic'),
                ('Oh !Mr.Smith!', 'heuristic'),
                ('"!...what!"', 'heuristic'),
                ('if (!foo.bar && !baz.qux!)', 'heuristic'),
                # Valid Textile, but cannot be told apart from normal text
                ('!cover!', 'heuristic'),
                ('!cover.png!', 'textile'),
                ('Map:!map.JPG!', 'textile'),
                ('!https://example.com/image?id=1!', 'textile'),
                ('!(my class)images/map.png!', 'textile'),
                ('!>{width: 50%}map.png!', 'textile'),
                ('!>images/map.png(Map)!:https://example.com', 'textile'),
                ('!{width: 50%}images/map.png(A map of the town)!', 'textile'),
            ):
                with self.subTest(text=text):
                    self.assertEqual(detect_formatting_type('\n\n'.join([text] * 10)), expected)

        def test_split_long_text(self) -> None:
            from calibre.ebooks.txt.processor import split_long_paragraphs

            for text in ('First sentence. ' * 1600, 'One.' + '雪' * 12000, '🐉' * 5200):
                with self.subTest(start=text[:10]):
                    parts = split_long_paragraphs([text], 16)
                    self.assertGreater(len(parts), 1)
                    self.assertTrue(all(parts))
                    self.assertEqual(''.join(parts), text)
                    self.assertLessEqual(max(len(p.encode('utf-8')) for p in parts), 16 * 1024)

        def test_split_escaped_text(self) -> None:
            from itertools import accumulate

            from lxml import etree

            from calibre.ebooks.oeb.transforms.split import MIN_SPLIT_SIZE
            from calibre.ebooks.txt.processor import convert_basic

            paragraph = 'x&' * 50000
            text = 'Intro.\n' + paragraph
            self.assertEqual(convert_basic(text).count('<p>'), 2)
            result = convert_basic(text, epub_split_size_kb=260)
            parts = etree.fromstring(result.encode('utf-8')).xpath('//p/text()')
            self.assertEqual(parts[0], 'Intro.')
            self.assertEqual(''.join(parts[1:]), paragraph)
            self.assertLess(max(len(line) for line in result.splitlines()), 260 * 1024)

            # Even an unescaped line at the limit needs room for XHTML markup.
            line = 'a' * (260 * 1024)
            result = convert_basic(line + '\nTail', epub_split_size_kb=260)
            parts = etree.fromstring(result.encode('utf-8')).xpath('//p/text()')
            self.assertEqual(''.join(parts[:-1]), line)
            self.assertEqual(parts[-1], 'Tail')
            self.assertLess(max(len(p) for p in parts), len(line))

            result = convert_basic('a' * 4096 + '. ' + 'b' * 12286, epub_split_size_kb=16)
            parts = etree.fromstring(result.encode('utf-8')).xpath('//p/text()')
            # The EPUB splitter needs at least one usable break with enough text on both sides.
            offsets = accumulate(map(len, parts))
            self.assertTrue(any(MIN_SPLIT_SIZE <= pos <= 16384 - MIN_SPLIT_SIZE for pos in offsets))

        def test_paragraphs_not_split_needlessly(self) -> None:
            from calibre.ebooks.txt.processor import convert_basic

            for sizes, flow_size in (
                # Everything fits in one file
                ([7000], 16),
                ([240 * 1024], 260),
                ([255 * 1024], 260),
                # The EPUB splitter can split between the paragraphs
                ([7000] * 20, 16),
                ([6144, 12288, 12288], 16),
                ([1500] * 40, 11),
            ):
                with self.subTest(sizes=sizes[:3], flow_size=flow_size):
                    html = convert_basic('\n\n'.join('a' * size for size in sizes), epub_split_size_kb=flow_size)
                    self.assertEqual(html.count('<p>'), len(sizes))

            # The paragraphs on either side are too small to be split off
            html = convert_basic('\n\n'.join('a' * size for size in (4000, 9000, 4000)), epub_split_size_kb=16)
            self.assertGreater(html.count('<p>'), 3)

        def test_split_adjacent_txt_paragraphs(self) -> None:
            from pathlib import Path
            from zipfile import ZipFile

            from lxml import etree

            from calibre.customize.conversion import OptionRecommendation
            from calibre.ebooks.conversion.plumber import Plumber
            from calibre.ptempfile import TemporaryDirectory
            from calibre.utils.logging import DevNull

            # Splitting only some of these paragraphs, or splitting them into 8
            # and 4 KiB, can leave a 4/8/4 KiB subtree with no usable split point.
            with TemporaryDirectory() as tdir:
                src, dest = Path(tdir) / 'input.txt', Path(tdir) / 'output.epub'
                paragraphs = ['a' * 6144, 'b' * 12288, 'c' * 12288]
                src.write_text('\n'.join(paragraphs), encoding='utf-8')
                conv = Plumber(str(src), str(dest), DevNull())
                conv.merge_ui_recommendations([
                    (key, value, OptionRecommendation.HIGH)
                    for key, value in (('flow_size', 16), ('paragraph_type', 'off'), ('formatting_type', 'plain'), ('no_default_epub_cover', True))
                ])
                conv.run()
                with ZipFile(dest) as zf:
                    pages = [zf.read(name) for name in sorted(zf.namelist()) if name.endswith(('.html', '.xhtml'))]
                self.assertLessEqual(max(map(len, pages)), 16 * 1024)
                text = ''.join(''.join(etree.fromstring(page).xpath('//*[local-name()="p"]//text()')) for page in pages)
                self.assertEqual(text, ''.join(paragraphs))

        def test_smart_quotes_in_long_txt(self) -> None:
            from calibre.ebooks.conversion.preprocess import smarten_punctuation
            from calibre.ebooks.txt.processor import convert_basic

            for count in (35004, 40000):
                html = convert_basic('It&apos;s ' * count, epub_split_size_kb=260, smarten_punctuation=True)
                result = smarten_punctuation(html)
                self.assertEqual(result.count('It’s'), count)
                self.assertLess(max(len(line.encode()) for line in result.splitlines()), 260 * 1024)

            # Space is reserved only for the punctuation in each chunk, not in all the text
            html = convert_basic('"Yes," he said. ' * 65536, epub_split_size_kb=260, smarten_punctuation=True)
            self.assertLessEqual(html.count('<p>'), 7)
            self.assertLess(max(len(line.encode()) for line in smarten_punctuation(html).splitlines()), 260 * 1024)

        def test_txtz_extension_formatting(self) -> None:
            self.assertEqual(txtz_file_ext('book.md'), 'md')
            self.assertEqual(txtz_file_ext('book.MARKDOWN'), 'markdown')
            self.assertEqual(txtz_formatting_for_extension('.md'), 'markdown')
            self.assertEqual(txtz_formatting_for_extension('markdown'), 'markdown')
            self.assertEqual(txtz_formatting_for_extension('.textile'), 'textile')
            self.assertIsNone(txtz_formatting_for_extension('.txt'))

        def test_txtz_opf_extension_case(self) -> None:
            from pathlib import Path

            from calibre.ebooks.conversion.plumber import Plumber
            from calibre.ptempfile import TemporaryDirectory
            from calibre.utils.logging import DevNull
            from calibre.utils.zipfile import ZipFile

            opf = '<package><text-formatting>textile</text-formatting></package>'
            with TemporaryDirectory() as tdir:
                src, dest = Path(tdir) / 'input.txtz', Path(tdir) / 'output.txt'
                with ZipFile(str(src), 'w') as zf:
                    zf.writestr('index.txt', 'h1. Heading')
                    zf.writestr('metadata.OPF', opf)
                Plumber(str(src), str(dest), DevNull()).run()
                self.assertEqual(dest.read_text(encoding='utf-8').strip(), 'Heading')

        def test_txtz_metadata(self) -> None:
            from pathlib import Path

            from calibre.ebooks.conversion.plumber import Plumber
            from calibre.ebooks.metadata.extz import get_metadata
            from calibre.ptempfile import TemporaryDirectory
            from calibre.utils.logging import DevNull
            from calibre.utils.zipfile import ZipFile

            opf = '''<package><metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
            <dc:Title>OPF title</dc:Title><dc:Identifier scheme="GOODREADS">5907</dc:Identifier></metadata></package>'''
            with TemporaryDirectory() as tdir:
                src, dest = Path(tdir) / 'input.txtz', Path(tdir) / 'output.txtz'
                # Markdown can have its own metadata, the OPF takes precedence
                with ZipFile(str(src), 'w') as zf:
                    zf.writestr('index.md', 'title: Text title\nauthors: Text Author\n\nBody')
                    zf.writestr('metadata.opf', opf)
                Plumber(str(src), str(dest), DevNull()).run()
                with dest.open('rb') as f:
                    mi = get_metadata(f)
                self.assertEqual((mi.title, mi.authors, mi.get_identifiers()), ('OPF title', ['Text Author'], {'goodreads': '5907'}))

        def test_txt_unwrap_lines(self) -> None:
            import unicodedata

            from calibre.ebooks.conversion.utils import HeuristicProcessor

            unwrap = HeuristicProcessor().punctuation_unwrap
            for line in ('The sea was calm', 'Η θάλασσα ήταν ήρεμη', 'ἐν τῇ θαλάσσῃ', 'הים היה שקט', 'הַיָּם הָיָה רָגוּעַ', 'كان البحر هادئًا،', 'دریا آرام بود'):
                self.assertEqual(unwrap(5, f'{line}\n{line}', 'txt'), f'{line} {line}')
            # Korean is space-separated, so its lines are joined with a space
            for line in ('바다 위가 잔잔했다', unicodedata.normalize('NFD', '바다 위가 잔잔했다'), '바다 위가 잔잔\ud7cb'):
                self.assertEqual(unwrap(5, f'{line}\n{line}', 'txt'), f'{line} {line}')
                self.assertEqual(unwrap(5, f'<p>{line}</p>\n<p><i>{line}</i></p>', 'html'), f'<p>{line} <i>{line}</i></p>')
            for line in ('هل كان البحر هادئا؟', 'سمندر پرسکون تھا۔', 'الفصل ٤', 'ــ المترجم ــ'):
                self.assertEqual(unwrap(5, f'{line}\n{line}', 'txt'), f'{line}\n{line}')
            # Chinese and Japanese lines are joined without a space
            for line in ('海上風平浪靜', '海は穏やかだった、そして', '風很大，我們沿著河岸走'):
                self.assertEqual(unwrap(5, f'{line}\n{line}', 'txt'), line + line)
                self.assertEqual(unwrap(5, f'  {line}\n    {line}', 'txt'), f'  {line}{line}')
                self.assertEqual(unwrap(5, f'<p>{line}</p>\n<p><i>{line}</i></p>', 'html'), f'<p>{line}<i>{line}</i></p>')
            for line in ('海上風平浪靜（其一）', '本を読んだのて\u3099', 'ﾊﾝｶｸﾉﾓｼﾞﾃﾞｽ', 'アイヌ語のㇷ'):
                self.assertEqual(unwrap(5, f'{line}\n{line}', 'txt'), line + line)
                self.assertEqual(unwrap(5, f'{line}\u3000\n{line}', 'txt'), line + line)
            # Lines much shorter than the longest ones are not hard wrapped
            for heading, long_line in (
                ('第一章重新回到那個夏天', '海上風平浪靜' * 5),
                ('제2장 아무도 돌아오지 않는 바닷가 마을', '그는 오래된 배를 타고 천천히 강을 건너며 어린 시절의 여름을'),
            ):
                for fmt, template in (('txt', '{}\n{}'), ('html', '<p><span class="a long class name">{}</span></p>\n<p>{}</p>')):
                    text = template.format(heading, long_line)
                    self.assertEqual(unwrap(5, text, fmt), text)
            # An ideographic space indent starts a new paragraph
            for fmt, text in (('txt', '海上風平浪靜\n\u3000\u3000海上風平浪靜'), ('html', '<p>海上風平浪靜</p>\n<p><i>\u3000海上風平浪靜</i></p>')):
                self.assertEqual(unwrap(5, text, fmt), text)
            h = HeuristicProcessor()
            text = '<p>\u3000\u3000海</p>'
            self.assertIn(text, h.strip_leading_paragraph_space(h.arrange_htm_line_endings(text)))
            for line in ('海上風平浪靜。', '海は穏やかだった！', '他說：「走吧」', '바다 위가 잔잔했다.', 'ㅋㅋㅋ'):
                self.assertEqual(unwrap(5, f'{line}\n{line}', 'txt'), f'{line}\n{line}')

        def test_txt_italicize_scene_breaks(self) -> None:
            from calibre.ebooks.conversion.utils import HeuristicProcessor

            italicize = HeuristicProcessor().markup_italicis
            for expected in (
                '* *',
                '* * *',
                '~ ~ ~',
                '_ _ _',
                '/ / /',
                # Italicized text after a scene break
                '*       *       *</p>\n<p>It was <i>late</i> now.',
                '* * * *</p>\n<p><i>“No,”</i> he said.',
                '* A footnote.</p>\n<p>* * *</p>\n<p>It was <i>late</i> now.',
                # Omissions
                'He wrote * * * that he was <i>ill</i> * * *, and <i>asked</i> for money.',
                '“* * * these truths,” he wrote, “* * * are <i>self-evident</i>.”',
                'He wrote * * * <i>“No,”</i> and left.',
                # Omissions inside italicized text
                '<i>He wrote * * * and left</i>.',
                # No space after the break
                '* * *It was late* now',
                # A stray marker before a scene break
                'A *footnote</p>\n<p>* * *</p>\n<p>Another* one.',
            ):
                expected = f'<p>One</p>\n<p>{expected}</p>'
                self.assertEqual(italicize(expected.replace('<i>', '*').replace('</i>', '*')), expected)
            for text, expected in (
                ('_* * *_', '<i>* * *</i>'),
                ('He wrote * * * _(again)_.', 'He wrote * * * <i>(again)</i>.'),
                ('* * * *Late* now', '* * * <i>Late</i> now'),
                ('*a / / / b*', '<i>a / / / b</i>'),
                ('_a * * * b_', '<i>a * * * b</i>'),
            ):
                self.assertEqual(italicize(f'<p>One</p>\n<p>{text}</p>'), f'<p>One</p>\n<p>{expected}</p>')

        def test_txt_decode_bom(self) -> None:
            text = '\ufeffHello world.'
            for enc in ('utf-16-be', 'utf-16-le', 'utf-32-be', 'utf-32-le'):
                raw = text.encode(enc)
                self.assertEqual(decode_txt(raw, enc), 'Hello world.')
                self.assertEqual(decode_txt(raw, enc.rpartition('-')[0]), 'Hello world.')
            self.assertEqual(decode_txt(text.encode('utf-8'), 'utf-8'), 'Hello world.')
            self.assertEqual(decode_txt(text.encode('utf-8'), 'cp1252'), 'Hello world.')

        def test_detect_txt_encoding(self) -> None:
            def t(text: str, enc: str = 'utf-8') -> None:
                raw = text.encode(enc)
                self.assertEqual(decode_txt(raw, detect_txt_encoding(raw), autodetected=True), text, enc)

            # UTF-8 with only a few non-ASCII characters
            text = 'The quick brown fox jumps over the lazy dog. ' * 40
            for extra in ('it’s', 'café', '—', '🔥', '中文'):
                t(f'{text}{extra}{text}')
            t(text)
            text = '話說天下大勢，分久必合，合久必分。' * 20
            for enc in ('utf-8', 'big5', 'utf-16'):
                t(text, enc)
            t('Ça a été très agréable. ' * 20, 'cp1252')
            # CP932 extensions in text detected as Shift_JIS
            t('日本語の文章です。今日はいい天気ですね。本を読むのは楽しいです。㈱①髙' * 5, 'cp932')
            t('안녕하세요. 오늘은 날씨가 좋습니다. 책을 읽는 것은 즐겁습니다. ' * 5, 'cp949')

            # Slightly damaged UTF-8
            raw = ('it’s ' * 8).encode('utf-8')
            for damaged in (raw + b'\xff', raw + '’'.encode()[:-1]):
                self.assertEqual(detect_txt_encoding(damaged), 'utf-8')
            # A legacy encoding that ends like a truncated UTF-8 sequence
            self.assertNotEqual(detect_txt_encoding(('The café was closé' * 20).encode('cp1252')), 'utf-8')

        def test_detected_big5_extensions(self) -> None:
            # 裏 and € are CP950 extensions, ‧ and ～ are valid Big5 bytes that keep
            # their Big5 mappings
            text = '哈利‧波特走進屋裏，價錢是十€，～'
            raw = text.encode('cp950')
            expected = text.replace('‧', '•').replace('～', '∼')
            self.assertEqual(decode_txt(raw, 'big5', autodetected=True), expected)
            # Explicitly specified encodings are used as is
            self.assertIn('\ufffd', decode_txt(raw, 'big5'))
            self.assertEqual(decode_txt(raw, 'cp950', autodetected=True), text)
            # 嘅 and 㗎 are HKSCS extensions
            text = '佢嘅嘢㗎'
            self.assertEqual(decode_txt(text.encode('big5hkscs'), 'big5', autodetected=True), text)
            # Valid Big5 is unchanged, F9FE follows HKSCS and invalid or truncated
            # sequences are still replaced, without swallowing the following ASCII
            text = '地球♁，太陽☉。'
            self.assertEqual(decode_txt(text.encode('big5'), 'big5', autodetected=True), text)
            self.assertEqual(decode_txt(b'\xf9\xfe', 'big5', autodetected=True), '\uffed')
            self.assertEqual(decode_txt(b'a\x80b\xa4', 'big5', autodetected=True), 'a\ufffdb\ufffd')
            self.assertEqual(decode_txt(b'\xa4\x7fa', 'big5', autodetected=True), '\ufffd\x7fa')

        def test_non_ascii_space_indent(self) -> None:
            from calibre.ebooks.txt.processor import remove_indents
            from calibre.ebooks.txt.processor import separate_paragraphs_print_formatted as sep

            txt = '\u3000\u3000第一段的第一行\n第一段的第二行\n\u3000第二段\n\u2003Third\n\xa0\xa0Fourth\n \tFifth'
            self.assertEqual(sep(txt), '\n' + txt.replace('\n', '\n\n').replace('\n\n第一段的第二行', '\n第一段的第二行'))
            # Lines of only Unicode spaces do not start paragraphs, ASCII ones still do
            for line in ('\u3000', '\xa0\xa0\xa0', ' \u3000 '):
                self.assertEqual(sep(f'One\n{line}\nTwo'), f'One\n{line}\nTwo')
            self.assertEqual(sep('One\n   \nTwo'), 'One\n\n   \nTwo')
            # Separators that str.isspace() accepts are neither text nor line breaks
            for txt in ('One\n\u3000\x1cTwo', 'One\n\u3000\u2029Two', 'One\n\x1c\x1cTwo'):
                self.assertEqual(sep(txt), txt)
            self.assertEqual(remove_indents('One\n\x1c\x1cTwo'), 'One\n\x1c\x1cTwo')
            self.assertEqual(remove_indents('\u3000\u3000A\n \u3000B\n\xa0\xa0C\n\f\v\t D'), 'A\nB\nC\nD')

        def test_wide_space_paragraph_detection(self) -> None:
            from calibre.ebooks.txt.processor import detect_paragraph_type

            line = '字' * 30
            self.assertEqual(detect_paragraph_type(f'\u3000{line}\n{line}\n' * 20), 'print')

        def test_cjk_line_joining(self) -> None:
            from calibre.ebooks.txt.processor import block_to_single_line as join

            self.assertEqual(join('第一行\n第二行。\n“引號”\nかな\nカナ\nＡ'), '第一行第二行。“引號”かなカナＡ')
            self.assertEqual(join('中文\nLatin\n中文\n한국어\n한국어'), '中文 Latin 中文 한국어 한국어')
            self.assertEqual(join('Latin—\n“Quote”'), 'Latin— “Quote”')
            # Korean has spaces between words, even when they are in Chinese characters
            self.assertEqual(
                join('한국어 大韓民國\n大統領\n\n第一行\n第二行\n\n\n（韓國語）\n（參考） 한국어'),
                '한국어 大韓民國 大統領\n\n第一行第二行\n\n\n（韓國語） （參考） 한국어',
            )

        def test_preserve_spaces(self) -> None:
            from calibre.ebooks.txt.processor import preserve_spaces

            nbsp = '&nbsp;'
            self.assertEqual(preserve_spaces('a b  c'), f'a b {nbsp}c')
            self.assertEqual(preserve_spaces('  A  B\n   C   D\n E'), f'{nbsp * 2}A {nbsp}B\n{nbsp * 3}C {nbsp * 2}D\n E')

        def test_markdown_toc_ids(self) -> None:
            import re

            from calibre.ebooks.txt.processor import convert_markdown

            html = convert_markdown(
                '## 第一卷\n\n### 第7章 黄山\n\n## 第二卷\n\n## Chapter One\n\n## 2024 Review\n\n## id7\n\n'
                '[a](#2024-review) [b](#chapter-one) [c](#_1) [d](#missing) [e](#7) <a href="#_2">f</a>\n\n[TOC]\n'
            )
            self.assertEqual(re.findall(r'<h[23] id="([^"]+)"', html), ['id_1', 'id7_1', 'id_2', 'chapter-one', 'id2024-review', 'id7'])
            self.assertEqual(
                re.findall(r'<a href="#([^"]+)"', html),
                ['id2024-review', 'chapter-one', 'id_1', 'missing', 'id7_1', 'id_2', 'id_1', 'id7_1', 'id_2', 'chapter-one', 'id2024-review', 'id7'],
            )

        def test_polyglot_text_images_stay_inside_base_dir(self) -> None:
            import os
            import tempfile

            from calibre.ebooks.txt.processor import get_images_from_polyglot_text

            with tempfile.TemporaryDirectory() as tdir:
                base = os.path.join(tdir, 'base')
                os.makedirs(os.path.join(base, 'img'))
                for path in (os.path.join(base, 'img', 'a.png'), os.path.join(tdir, 'outside.png')):
                    with open(path, 'wb') as f:
                        f.write(b'x')
                outside = os.path.join(tdir, 'outside.png')
                txt = f'![a](img/a.png) ![b](../outside.png) ![c](img/../../outside.png) ![d]({outside})'
                self.assertEqual(get_images_from_polyglot_text(txt, base, 'md'), {'img/a.png'})
                txt = f'![a](./img/a.png) ![a](img//a.png) ![a](img/a.png) ![b](./../outside.png) ![c](./img/./../../outside.png) ![d](./{outside})'
                self.assertEqual(get_images_from_polyglot_text(txt, base, 'md'), {'img/a.png'})
                txt = '!./img/a.png! !./../outside.png! !img/./../../outside.png!'
                self.assertEqual(get_images_from_polyglot_text(txt, base, 'textile'), {'img/a.png'})
                try:
                    os.symlink(tdir, os.path.join(base, 'link'), target_is_directory=True)
                except OSError, NotImplementedError:
                    return  # creating symlinks is unavailable
                self.assertEqual(get_images_from_polyglot_text('![a](link/outside.png) ![b](./link/./outside.png)', base, 'md'), set())

    return unittest.defaultTestLoader.loadTestsFromTestCase(TXTInputTest)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
