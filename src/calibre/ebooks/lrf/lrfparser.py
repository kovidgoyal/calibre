# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

import array
import logging
import os
import re
import sys
from itertools import chain
from typing import IO, TYPE_CHECKING, cast

from calibre import setup_cli_handlers
from calibre.ebooks.lrf.meta import LRFMetaFile
from calibre.ebooks.lrf.objects import BookAttr, Font, PageTree, StyleObject, Text, TOCObject, get_object, ruby_tags, xml
from calibre.utils.config import OptionParser
from calibre.utils.filenames import ascii_filename
from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest
    from collections.abc import Iterator

    from calibre.ebooks.lrf.objects import ImageStream, LRFObject


class LRFDocument(LRFMetaFile):
    class temp:
        title: str
        title_reading: str
        author: str
        author_reading: str
        book_id: str
        classification: str
        free_text: str
        publisher: str
        label: str
        category: str
        thumbnail: bytes | None
        language: str
        creator: str
        producer: str
        page: str
        thumbnail_extension: str
        dpi: int
        width: int
        height: int

    def __init__(self, stream: IO[bytes]) -> None:
        LRFMetaFile.__init__(self, stream)
        self.scramble_key = self.xor_key
        self.page_trees: list[PageTree] = []
        self.font_map: dict[str, Font] = {}
        self.image_map: dict[int, ImageStream] = {}
        self.toc: str | TOCObject = ''
        self.keep_parsing = True

    def parse(self) -> None:
        self._parse_objects()
        self.metadata = LRFDocument.temp()
        for a in (
            'title',
            'title_reading',
            'author',
            'author_reading',
            'book_id',
            'classification',
            'free_text',
            'publisher',
            'label',
            'category',
        ):
            setattr(self.metadata, a, getattr(self, a))
        self.doc_info = LRFDocument.temp()
        for a in ('thumbnail', 'language', 'creator', 'producer', 'page'):
            setattr(self.doc_info, a, getattr(self, a))
        self.doc_info.thumbnail_extension = self.thumbail_extension()
        self.device_info = LRFDocument.temp()
        for a in ('dpi', 'width', 'height'):
            setattr(self.device_info, a, getattr(self, a))

    def _parse_objects(self) -> None:
        self.objects: dict[int, LRFObject] = {}
        self._file.seek(self.object_index_offset)
        obj_array = array.array('I', self._file.read(4 * 4 * self.number_of_objects))
        if ord(array.array('i', [1]).tobytes()[0:1]) == 0:  # big-endian
            obj_array.byteswap()
        for i in range(self.number_of_objects):
            if not self.keep_parsing:
                break
            objid, objoff, objsize = obj_array[i * 4 : i * 4 + 3]
            self._parse_object(objid, objoff, objsize)
        for obj in self.objects.values():
            if not self.keep_parsing:
                break
            if hasattr(obj, 'initialize'):
                obj.initialize()  # ty: ignore[not-callable] hasattr() narrowing types it as object

    def _parse_object(self, objid: int, objoff: int, objsize: int) -> None:
        obj = get_object(self, self._file, objid, objoff, objsize, self.scramble_key)
        self.objects[objid] = obj
        if isinstance(obj, PageTree):
            self.page_trees.append(obj)
        elif isinstance(obj, TOCObject):
            self.toc = obj
        elif isinstance(obj, BookAttr):
            self.ruby_tags: dict[str, object] = {}
            for h in ruby_tags.values():
                attr = h[0]
                if isinstance(attr, str) and hasattr(obj, attr):
                    self.ruby_tags[attr] = getattr(obj, attr)

    def __iter__(self) -> Iterator[PageTree]:
        yield from self.page_trees

    def write_files(self) -> None:
        for obj in chain(self.image_map.values(), self.font_map.values()):
            with open(obj.file, 'wb') as f:
                f.write(cast('bytes', obj.stream))  # the stream has been read

    def to_xml(self, write_files: bool = True) -> str:
        bookinfo = '<BookInformation>\n<Info version="1.1">\n<BookInfo>\n'
        bookinfo += f'<Title reading="{xml(self.metadata.title_reading)}">{xml(self.metadata.title)}</Title>\n'
        bookinfo += f'<Author reading="{xml(self.metadata.author_reading)}">{xml(self.metadata.author)}</Author>\n'
        bookinfo += f'<BookID>{xml(self.metadata.book_id)}</BookID>\n'
        bookinfo += f'<Publisher reading="">{xml(self.metadata.publisher)}</Publisher>\n'
        bookinfo += f'<Label reading="">{xml(self.metadata.label)}</Label>\n'
        bookinfo += f'<Category reading="">{xml(self.metadata.category)}</Category>\n'
        bookinfo += f'<Classification reading="">{xml(self.metadata.classification)}</Classification>\n'
        bookinfo += f'<FreeText reading="">{xml(self.metadata.free_text)}</FreeText>\n</BookInfo>\n<DocInfo>\n'
        th = self.doc_info.thumbnail
        if th:
            prefix = ascii_filename(self.metadata.title)
            bookinfo += '<CThumbnail file="{}" />\n'.format(xml(prefix + '_thumbnail.' + self.doc_info.thumbnail_extension))
            if write_files:
                with open(prefix + '_thumbnail.' + self.doc_info.thumbnail_extension, 'wb') as f:
                    f.write(th)
        bookinfo += f'<Language reading="">{xml(self.doc_info.language)}</Language>\n'
        bookinfo += f'<Creator reading="">{xml(self.doc_info.creator)}</Creator>\n'
        bookinfo += f'<Producer reading="">{xml(self.doc_info.producer)}</Producer>\n'
        bookinfo += f'<SumPage>{xml(self.doc_info.page)}</SumPage>\n</DocInfo>\n</Info>\n{self.toc}</BookInformation>\n'
        pages = ''
        done_main = False
        pt_id = -1
        for page_tree in self:
            if not done_main:
                done_main = True
                pages += '<Main>\n'
                close = '</Main>\n'
                pt_id = page_tree.id
            else:
                pages += f'<PageTree objid="{page_tree.id}">\n'
                close = '</PageTree>\n'
            for page in page_tree:
                pages += str(page)
            pages += close
        traversed_objects = [int(i) for i in re.findall(r'objid="(\w+)"', pages)] + [pt_id]

        objects = '\n<Objects>\n'
        styles = '\n<Style>\n'
        for obj in self.objects:
            obj = self.objects[obj]
            if obj.id in traversed_objects:
                continue
            if isinstance(obj, (Font, Text, TOCObject)):
                continue
            if isinstance(obj, StyleObject):
                styles += str(obj)
            else:
                objects += str(obj)
        styles += '</Style>\n'
        objects += '</Objects>\n'
        if write_files:
            self.write_files()
        return '<BBeBXylog version="1.0">\n' + bookinfo + pages + styles + objects + '</BBeBXylog>'


def find_tests() -> unittest.TestSuite:
    import contextlib
    import unittest
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from calibre.customize.conversion import OptionRecommendation
    from calibre.ebooks.conversion.plumber import Plumber
    from calibre.utils.logging import DevNull
    from calibre.utils.xml_parse import safe_xml_fromstring

    class LRFTest(unittest.TestCase):
        def test_lrf_literal_entity_text(self) -> None:
            with TemporaryDirectory() as tdir:
                src, lrf, txt = (Path(tdir) / name for name in ('input.html', 'book.lrf', 'output.txt'))
                src.write_text(
                    '<html><head><title>T &amp;amp; &amp;copy;</title></head><body><h2>H &amp; &lt;h&gt;</h2>'
                    '<p>&amp;lt;b&amp;gt; &amp;#60; a &amp; b &lt;i&gt;</p></body></html>',
                    encoding='utf-8',
                )
                plumber = Plumber(str(src), str(lrf), DevNull())
                plumber.merge_ui_recommendations([('level1_toc', '//h:h2', 3)])
                plumber.run()
                plumber = Plumber(str(lrf), str(txt), DevNull())
                plumber.run()
                text = txt.read_text(encoding='utf-8')
            for expected in ('H & <h>', '&lt;b&gt; &#60; a & b <i>'):
                self.assertIn(expected, text)
            self.assertEqual(plumber.oeb.metadata.title[0].value, 'T &amp; &copy;')
            self.assertIn('H & <h>', [item.title for item in plumber.oeb.toc])

        def test_lrf_output_tags(self) -> None:
            from calibre.ebooks.lrf.meta import get_metadata

            with TemporaryDirectory() as tdir:
                src, lrf = (Path(tdir) / name for name in ('input.html', 'book.lrf'))
                src.write_text('<html><head><title>T</title></head><body><p>Text</p></body></html>', encoding='utf-8')
                plumber = Plumber(str(src), str(lrf), DevNull())
                plumber.merge_ui_recommendations([('tags', 'tag one,ü tag', OptionRecommendation.HIGH)])
                plumber.run()
                with lrf.open('rb') as f:
                    self.assertEqual(get_metadata(f).tags, ['tag one', 'ü tag'])

        def test_lrf_set_metadata_tags(self) -> None:
            from calibre.ebooks.lrf.meta import LRFMetaFile, get_metadata, set_metadata
            from calibre.ebooks.metadata.book.base import Metadata

            with TemporaryDirectory() as tdir:
                src, lrf = (Path(tdir) / name for name in ('input.html', 'book.lrf'))
                src.write_text('<html><head><title>T</title></head><body><p>Text</p></body></html>', encoding='utf-8')
                Plumber(str(src), str(lrf), DevNull()).run()
                tags = ['tag one', 'ü tag', 'Ключ']
                with lrf.open('r+b') as f:
                    mi = Metadata('T', ['A'])
                    mi.tags = tags
                    set_metadata(f, mi)
                with lrf.open('rb') as f:
                    self.assertEqual(get_metadata(f).tags, tags)
                # The classification is read as a tag, it must not be duplicated or kept when the tag is removed
                with lrf.open('r+b') as f:
                    LRFMetaFile(f).classification = 'Zed'
                for tags in (['tag one', 'Zed'], ['tag one']):
                    with lrf.open('r+b') as f:
                        mi.tags = tags
                        set_metadata(f, mi)
                    with lrf.open('rb') as f:
                        self.assertEqual(get_metadata(f).tags, tags)
                # Changing the tags of metadata that was read from the file
                with lrf.open('r+b') as f:
                    mi = get_metadata(f)
                    mi.tags = ['changed']
                    set_metadata(f, mi)
                with lrf.open('rb') as f:
                    self.assertEqual(get_metadata(f).tags, ['changed'])
                # A category that is set explicitly, as by ebook-meta --category, is still written
                with lrf.open('r+b') as f:
                    mi.category = 'History'
                    set_metadata(f, mi)
                with lrf.open('rb') as f:
                    self.assertEqual(get_metadata(f).tags, ['History'])
                # Empty tags are only removed from the file when asked for
                mi = Metadata('T', ['A'])
                for null_fields, expected in (((), ['History']), (('tags',), [])):
                    with lrf.open('r+b') as f:
                        set_metadata(f, mi, null_fields=null_fields)
                    with lrf.open('rb') as f:
                        self.assertEqual(get_metadata(f).tags, expected)

        def test_lrf_set_metadata_clear_fields(self) -> None:
            from calibre.ebooks.lrf.meta import get_metadata, set_metadata
            from calibre.ebooks.metadata.book.base import Metadata

            with TemporaryDirectory() as tdir:
                src, lrf = (Path(tdir) / name for name in ('input.html', 'book.lrf'))
                src.write_text('<html><head><title>T</title></head><body><p>Text</p></body></html>', encoding='utf-8')
                Plumber(str(src), str(lrf), DevNull()).run()
                mi = Metadata('T', ['A'])
                mi.comments, mi.publisher = 'Comments', 'Pub'
                with lrf.open('r+b') as f:
                    set_metadata(f, mi)
                # Empty fields are only removed from the file when asked for
                for null_fields, expected in (((), ('Comments', 'Pub')), (('comments', 'publisher'), ('', None))):
                    with lrf.open('r+b') as f:
                        set_metadata(f, Metadata('T', ['A']), null_fields=null_fields)
                    with lrf.open('rb') as f:
                        o = get_metadata(f)
                        self.assertEqual((o.comments, o.publisher), expected)

        def test_lrf_set_metadata_authors(self) -> None:
            from calibre.ebooks.lrf.meta import get_metadata, set_metadata
            from calibre.ebooks.metadata.book.base import Metadata

            with TemporaryDirectory() as tdir:
                src, lrf = (Path(tdir) / name for name in ('input.html', 'book.lrf'))
                src.write_text('<html><head><title>T</title></head><body><p>Text</p></body></html>', encoding='utf-8')
                Plumber(str(src), str(lrf), DevNull()).run()
                authors = ['John Smith', 'Jane Doe', 'A & B']
                with lrf.open('r+b') as f:
                    set_metadata(f, Metadata('T', authors))
                with lrf.open('rb') as f:
                    self.assertEqual(get_metadata(f).authors, authors)

        def test_lrf_output_authors(self) -> None:
            from calibre.ebooks.lrf.meta import get_metadata
            from calibre.ebooks.metadata import authors_to_string

            authors = ['John Smith', 'AT&T']
            with TemporaryDirectory() as tdir:
                src, lrf = (Path(tdir) / name for name in ('input.html', 'book.lrf'))
                src.write_text('<html><head><title>T</title></head><body><p>Text</p></body></html>', encoding='utf-8')
                plumber = Plumber(str(src), str(lrf), DevNull())
                plumber.merge_ui_recommendations([('authors', authors_to_string(authors), 3), ('header', True, 3)])
                plumber.run()
                with lrf.open('rb') as f:
                    self.assertEqual(get_metadata(f).authors, authors)
                    doc = LRFDocument(f)
                    doc.parse()
                    self.assertIn('T by John Smith &amp; AT&amp;T', doc.to_xml(write_files=False))

        def test_lrf_input_path_traversal(self) -> None:
            from calibre.ebooks.lrf.pylrs.pylrs import Book, Font

            with TemporaryDirectory() as tdir:
                base = Path(tdir)
                font, lrf, outside, cwd = base / 'f.ttf', base / 'book.lrf', base / 'outside', base / 'cwd'
                font.write_bytes(b'font data')
                outside.mkdir()
                cwd.mkdir()
                for path in ('../outside/evil', f'{outside.as_posix()}/evil', str(outside / 'evil')):
                    book = Book(title='T', author='A')
                    book.append(Font(file=str(font), fontname=path, fontfilename=str(font)))
                    # Names of output files are also read from the XML so it must not be possible to inject elements into it
                    facename = f'x"/><Page objid="{path}"/><TextStyle a="'
                    page = book.create_page()
                    book.append(page)
                    block = book.create_text_block(textStyle=book.create_text_style(fontfacename=facename))
                    block.Paragraph('Text')
                    page.append(block)
                    book.renderLrf(str(lrf))
                    with lrf.open('rb') as f, contextlib.chdir(cwd):
                        doc = LRFDocument(f)
                        doc.parse()
                        root = safe_xml_fromstring(doc.to_xml(), recover=False)
                    self.assertEqual(list(outside.iterdir()), [])
                    fonts = list(cwd.glob('*.ttf'))
                    self.assertEqual([x.read_bytes() for x in fonts], [b'font data'])
                    fonts[0].unlink()
                    self.assertEqual(len(root.xpath('//Page')), 1)
                    self.assertIn(facename, root.xpath('//TextStyle/@fontfacename'))

    return unittest.defaultTestLoader.loadTestsFromTestCase(LRFTest)


def option_parser() -> OptionParser:
    parser = OptionParser(usage=_('%prog book.lrf\nConvert an LRF file into an LRS (XML UTF-8 encoded) file'))
    parser.add_option('--output', '-o', default=None, help=_('Output LRS file'), dest='out')
    parser.add_option(
        '--dont-output-resources',
        default=True,
        action='store_false',
        help=_('Do not save embedded image and font files to disk'),
        dest='output_resources',
    )
    parser.add_option('--verbose', default=False, action='store_true', dest='verbose', help=_('Be more verbose'))
    return parser


def main(args: list[str] = sys.argv, logger: logging.Logger | None = None) -> int:
    parser = option_parser()
    opts, args = parser.parse_args(args)
    if logger is None:
        level = logging.DEBUG if opts.verbose else logging.INFO
        logger = logging.getLogger('lrf2lrs')
        setup_cli_handlers(logger, level)
    if len(args) != 2:
        parser.print_help()
        return 1
    if opts.out is None:
        opts.out = os.path.join(os.path.dirname(args[1]), os.path.splitext(os.path.basename(args[1]))[0] + '.lrs')
    logger.info(_('Parsing LRF...'))
    with open(args[1], 'rb') as r:
        d = LRFDocument(r)
        d.parse()
        logger.info(_('Creating XML...'))
        with open(os.path.abspath(os.path.expanduser(opts.out)), 'w', encoding='utf-8') as f:
            f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
            f.write(d.to_xml(write_files=opts.output_resources))
        logger.info(_('LRS written to ') + opts.out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
