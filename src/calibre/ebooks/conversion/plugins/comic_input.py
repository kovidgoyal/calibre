# License: GPLv3 Copyright: 2008, Kovid Goyal kovid@kovidgoyal.net

"""
Based on ideas from comiclrf created by FangornUK.
"""

import os
import shutil
import textwrap
from typing import IO, TYPE_CHECKING

from calibre import CurrentDir
from calibre.customize.conversion import InputFormatPlugin, OptionRecommendation
from calibre.ptempfile import PersistentTemporaryDirectory
from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.metadata.toc import TOC
    from calibre.utils.logging import Log


class ComicInput(InputFormatPlugin):
    name = 'Comic Input'
    author = 'Kovid Goyal'
    description = _('Optimize comic files (.cbz, .cbr, .cb7, .cbc) for viewing on portable devices')
    file_types = {'cbz', 'cbr', 'cb7', 'cbc'}
    is_image_collection = True
    commit_name = 'comic_input'
    core_usage = -1

    options = {
        OptionRecommendation(
            name='colors',
            recommended_value=0,
            help=_(
                'Reduce the number of colors used in the image. This works only'
                ' if you choose the PNG output format. It is useful to reduce file sizes.'
                ' Set to zero to turn off. Maximum value is 256. It is off by default.'
            ),
        ),
        OptionRecommendation(
            name='dont_normalize',
            recommended_value=False,
            help=_('Disable normalize (improve contrast) color range for pictures. Default: False'),
        ),
        OptionRecommendation(
            name='keep_aspect_ratio',
            recommended_value=False,
            help=_('Maintain picture aspect ratio. Default is to fill the screen.'),
        ),
        OptionRecommendation(name='dont_sharpen', recommended_value=False, help=_('Disable sharpening.')),
        OptionRecommendation(
            name='disable_trim',
            recommended_value=False,
            help=_('Disable trimming of comic pages. For some comics, trimming might remove content as well as borders.'),
        ),
        OptionRecommendation(
            name='landscape',
            recommended_value=False,
            help=_("Don't split landscape images into two portrait images. Instead, rotate them 90 degrees counterclockwise."),
        ),
        OptionRecommendation(
            name='wide',
            recommended_value=False,
            help=_(
                'Keep aspect ratio and scale image using screen height as image width for viewing in landscape mode.'
                ' Note that 25 pixels are added to the screen height when calculating the image width, to'
                ' account for the status bar on some devices. Ignored if --keep-aspect-ratio is also set.'
            ),
        ),
        OptionRecommendation(
            name='right2left',
            recommended_value=False,
            help=_('Used for right-to-left publications like manga. Causes landscape pages to be split into portrait pages from right to left.'),
        ),
        OptionRecommendation(
            name='despeckle',
            recommended_value=False,
            help=_('Enable Despeckle. Reduces speckle noise. May greatly increase processing time.'),
        ),
        OptionRecommendation(
            name='no_sort',
            recommended_value=False,
            help=_(
                "Don't sort the files found in the comic alphabetically by name. Instead sort them by"
                ' their modification time as stored in the comic archive, oldest first.'
            ),
        ),
        OptionRecommendation(
            name='output_format',
            choices=['png', 'jpg'],
            recommended_value='png',
            help=_(
                'The format that images in the created e-book '
                'are converted to. You can experiment to see which format gives '
                'you optimal size and look on your device.'
            ),
        ),
        OptionRecommendation(name='no_process', recommended_value=False, help=_('Apply no processing to the image')),
        OptionRecommendation(
            name='dont_grayscale',
            recommended_value=False,
            help=_('Do not convert the image to grayscale (black and white)'),
        ),
        OptionRecommendation(
            name='comic_image_size',
            recommended_value=None,
            help=_(
                'Specify the image size as width x height pixels, for example: 123x321. Normally,'
                ' an image size is automatically calculated from the output '
                'profile, this option overrides it. Note that images are not resized'
                ' if either dimension of the resized image would be 3000 pixels or larger.'
            ),
        ),
        OptionRecommendation(
            name='dont_add_comic_pages_to_toc',
            recommended_value=False,
            help=_('When converting a CBC do not add links to each page to the TOC. Note this only applies if the TOC has more than one section'),
        ),
    }

    recommendations = {
        ('margin_left', 0, OptionRecommendation.HIGH),
        ('margin_top', 0, OptionRecommendation.HIGH),
        ('margin_right', 0, OptionRecommendation.HIGH),
        ('margin_bottom', 0, OptionRecommendation.HIGH),
        ('insert_blank_line', False, OptionRecommendation.HIGH),
        ('remove_paragraph_spacing', False, OptionRecommendation.HIGH),
        ('change_justification', 'left', OptionRecommendation.HIGH),
        ('dont_split_on_pagebreaks', True, OptionRecommendation.HIGH),
        ('chapter', None, OptionRecommendation.HIGH),
        ('page_breaks_brefore', None, OptionRecommendation.HIGH),
        ('use_auto_toc', False, OptionRecommendation.HIGH),
        ('page_breaks_before', None, OptionRecommendation.HIGH),
        ('disable_font_rescaling', True, OptionRecommendation.HIGH),
        ('linearize_tables', False, OptionRecommendation.HIGH),
    }

    def resolve_collection_path(self, tdir: str, name: str) -> str | None:
        """Return the path to the file name from comics.txt in the extracted collection at tdir, or None if it is outside tdir"""
        from calibre.utils.filenames import is_path_inside, path_from_root

        try:
            fname = path_from_root(tdir, name, ignore_redundant_components=True)
        except ValueError:
            return None
        # Guard against symlinks pointing outside the collection
        if os.path.lexists(fname) and not is_path_inside(os.path.realpath(tdir), os.path.realpath(fname)):
            return None
        return fname

    def get_comics_from_collection(self, stream: IO[bytes]) -> list[list[str]]:
        from calibre.ebooks.metadata.archive import parse_comics_txt
        from calibre.libunzip import extract as zipextract

        def is_readable_file(path: str) -> bool:
            return os.path.isfile(path) and os.access(path, os.R_OK)

        tdir = PersistentTemporaryDirectory('_comic_collection')
        zipextract(stream, tdir)
        comics = []
        with CurrentDir(tdir):
            if not os.path.exists('comics.txt'):
                raise ValueError(f'{stream.name} is not a valid comic collection no comics.txt was found in the file')
            with open('comics.txt', 'rb') as f:
                raw = f.read()
            for name, title in parse_comics_txt(raw):
                fname = self.resolve_collection_path(tdir, name)
                if fname is None or not is_readable_file(fname):
                    # For backwards compatibility, also accept names with # replaced by _
                    fname = self.resolve_collection_path(tdir, name.replace('#', '_'))
                if fname is None:
                    self.log.warning(f'The comic {name} listed in comics.txt is not inside the collection, ignoring it')
                    continue
                if not title:
                    title = os.path.basename(fname).rpartition('.')[0]
                if is_readable_file(fname):
                    comics.append([title, fname])
                else:
                    self.log.warning(f'The comic {name} listed in comics.txt was not found in the collection, ignoring it')
        if not comics:
            raise ValueError(f'{stream.name} has no comics')
        return comics

    def extract_pages(self, comic: str) -> str:
        """Extract the images of the pages of the comic into a new temporary directory and return its path"""
        from calibre.ebooks.comic.input import extract_comic

        return extract_comic(comic)

    def read_metadata(self, stream: IO[bytes]) -> Metadata:
        from calibre.ebooks.metadata import MetaInformation

        return MetaInformation(os.path.basename(stream.name).rpartition('.')[0], [_('Unknown')])

    def get_pages(self, comic: str, tdir2: str) -> list[str]:
        from calibre.ebooks.comic.input import find_pages, process_pages

        tdir = self.extract_pages(comic)
        new_pages = find_pages(tdir, sort_on_mtime=self.opts.no_sort, verbose=self.opts.verbose)
        thumbnail = None
        if not new_pages:
            raise ValueError(f'Could not find any pages in the comic: {comic}')
        if self.opts.no_process:
            n2 = []
            for i, page in enumerate(new_pages):
                n2.append(os.path.join(tdir2, f'{i} - {os.path.basename(page)}'))
                shutil.copyfile(page, n2[-1])
            new_pages = n2
        else:
            new_pages, failures = process_pages(new_pages, self.opts, self.report_progress, tdir2)
            if failures:
                self.log.warning('Could not process the following pages (run with --verbose to see why):')
                for f in failures:
                    self.log.warning('\t', f)
            if not new_pages:
                raise ValueError(f'Could not find any valid pages in comic: {comic}')
            thumbnail = os.path.join(tdir2, 'thumbnail.' + self.opts.output_format.lower())
            if not os.access(thumbnail, os.R_OK):
                thumbnail = None
        return new_pages

    def get_images(self) -> list[str]:
        return self._images

    def convert(self, stream: IO[bytes], options: Values, file_ext: str, log: Log, accelerators: dict[str, str]) -> str:
        from calibre.ebooks.metadata.opf2 import OPFCreator
        from calibre.ebooks.metadata.toc import TOC

        opts = options
        self.opts, self.log = opts, log
        if file_ext == 'cbc':
            comics_ = self.get_comics_from_collection(stream)
        else:
            comics_ = [['Comic', os.path.abspath(stream.name)]]
        mi = self.read_metadata(stream)
        stream.close()
        comics = []
        num_pages_per_comic = []
        for i, x in enumerate(comics_):
            title, fname = x
            cdir = f'comic_{i + 1}' if len(comics_) > 1 else '.'
            cdir = os.path.abspath(cdir)
            if not os.path.exists(cdir):
                os.makedirs(cdir)
            pages = self.get_pages(fname, cdir)
            if not pages:
                continue
            num_pages_per_comic.append(len(pages))
            if self.for_viewer:
                comics.append((title, pages, [self.create_viewer_wrapper(pages, cdir)]))
            else:
                wrappers = self.create_wrappers(pages)
                comics.append((title, pages, wrappers))

        if not comics:
            raise ValueError(f'No comic pages found in {stream.name}')

        opf = OPFCreator(os.getcwd(), mi)
        entries = []

        def href(x: str) -> str:
            if len(comics) == 1:
                return os.path.basename(x)
            return '/'.join(x.split(os.sep)[-2:])

        cover_href = None
        for comic in comics:
            pages, wrappers = comic[1:]
            page_entries = [(x, None) for x in map(href, pages)]
            entries += [(w, None) for w in map(href, wrappers)] + page_entries
            if cover_href is None and page_entries:
                cover_href = page_entries[0][0]
        opf.create_manifest(entries)
        spine = []
        for comic in comics:
            spine.extend(map(href, comic[2]))
        self._images = []
        for comic in comics:
            self._images.extend(comic[1])
        opf.create_spine(spine)
        if self.for_viewer and cover_href:
            if os.path.isabs(cover_href):
                cover_href = os.path.relpath(cover_href).replace(os.sep, '/')
            assert opf.guide is not None  # created by OPFCreator.__init__()
            opf.guide.set_cover(cover_href)
        toc = TOC()
        if len(comics) == 1:
            wrappers = comics[0][2]
            if self.for_viewer:
                wrapper_page_href = href(wrappers[0])
                page_hrefs = [f'{wrapper_page_href}#page_{i + 1}' for i in range(num_pages_per_comic[0])]
            else:
                page_hrefs = list(map(href, wrappers))
            self.add_pages_to_toc(toc, page_hrefs)
        else:
            po = 0
            for num_pages, comic in zip(num_pages_per_comic, comics):
                po += 1
                wrappers = comic[2]
                stoc = toc.add_item(href(wrappers[0]), None, comic[0], play_order=po)
                if not opts.dont_add_comic_pages_to_toc:
                    if self.for_viewer:
                        wrapper_page_href = href(wrappers[0])
                        for i in range(num_pages):
                            stoc.add_item(f'{wrapper_page_href}#page_{i + 1}', None, _('Page') + f' {i + 1}', play_order=po)
                            po += 1
                    else:
                        for i, x in enumerate(wrappers):
                            stoc.add_item(href(x), None, _('Page') + f' {i + 1}', play_order=po)
                            po += 1
        opf.set_toc(toc)
        with open('metadata.opf', 'wb') as m, open('toc.ncx', 'wb') as n:
            opf.render(m, n, 'toc.ncx')
        return os.path.abspath('metadata.opf')

    def add_pages_to_toc(self, toc: TOC, page_hrefs: list[str]) -> None:
        """Add entries to toc for a book with a single comic, whose pages are at page_hrefs"""
        for i, x in enumerate(page_hrefs):
            toc.add_item(x, None, _('Page') + f' {i + 1}', play_order=i)

    def create_wrappers(self, pages: list[str]) -> list[str]:
        from calibre.ebooks.oeb.base import XHTML_NS, urlquote

        wrappers = []
        WRAPPER = textwrap.dedent('''\
        <html xmlns="%s">
            <head>
                <meta charset="utf-8"/>
                <title>Page #%d</title>
                <style type="text/css">
                    @page { margin:0pt; padding: 0pt}
                    body { margin: 0pt; padding: 0pt}
                    div { text-align: center }
                </style>
            </head>
            <body>
                <div>
                    <img src="%s" alt="comic page #%d" />
                </div>
            </body>
        </html>
        ''')
        dir = os.path.dirname(pages[0])
        for i, page in enumerate(pages):
            wrapper = WRAPPER % (XHTML_NS, i + 1, urlquote(os.path.basename(page)), i + 1)
            page = os.path.join(dir, f'page_{i + 1}.xhtml')
            with open(page, 'wb') as f:
                f.write(wrapper.encode('utf-8'))
            wrappers.append(page)
        return wrappers

    def create_viewer_wrapper(self, pages: list[str], cdir: str) -> str:
        from calibre.ebooks.oeb.base import XHTML_NS, urlquote

        def page(pnum: int, src: str) -> str:
            return f'<img id="page_{pnum + 1}" src="{urlquote(os.path.basename(src))}"></img>'

        pages_html = '\n'.join(page(i, src) for i, src in enumerate(pages))
        base = os.path.dirname(pages[0])
        wrapper = f'''
        <html xmlns="{XHTML_NS}">
            <head>
                <meta charset="utf-8"/>
                <style type="text/css">
                html, body, img {{ height: 100vh; display: block; margin: 0; padding: 0; border-width: 0; }}
                img {{
                    width: 100%; height: 100%;
                    object-fit: contain;
                    margin-left: auto; margin-right: auto;
                    max-width: 100vw; max-height: 100vh;
                    top: 50vh; transform: translateY(-50%);
                    position: relative;
                    page-break-after: always;
                }}
                </style>
            </head>
            <body>
            {pages_html}
            </body>
        </html>
        '''
        path = os.path.join(base, cdir, 'wrapper.xhtml')
        with open(path, 'wb') as f:
            f.write(wrapper.encode('utf-8'))
        return path


def find_tests() -> unittest.TestSuite:
    import io
    import struct
    import tempfile
    import unittest
    import zipfile
    import zlib

    from calibre.utils.logging import DevNull

    class ComicCollectionTest(unittest.TestCase):
        def test_collection_path_traversal(self) -> None:
            with tempfile.TemporaryDirectory() as tdir:
                outside = os.path.join(tdir, 'outside.cbz')
                with open(outside, 'wb') as f:
                    f.write(b'secret')
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w') as zf:
                    zf.writestr('sub/good.cbz', b'good')
                    # A folder with the listed name must not prevent the name with # replaced by _ from being used
                    zf.writestr('a#1.cbz/x', b'')
                    zf.writestr('a_1.cbz', b'good')
                    lines = ['sub/good.cbz:Good', './sub/good.cbz:Dot', f'{outside}:Abs', 'C:/x.cbz', 'C:x.cbz', './C:/x.cbz', 'sub', './sub', 'a#1.cbz:Hash']
                    # Path of outside relative to the root of its drive (relpath() fails on
                    # Windows when the CWD drive differs from the temp dir drive)
                    rel_outside = os.path.splitdrive(outside)[1].replace(os.sep, '/').lstrip('/')
                    lines += ['../' * n + rel_outside for n in range(1, 20)]
                    lines += ['./' + '.././' * n + rel_outside for n in range(1, 20)]
                    zf.writestr('comics.txt', '\n'.join(lines))
                buf.seek(0)
                buf.name = 'test.cbc'
                plugin = ComicInput(None)
                plugin.log = DevNull()
                comics = plugin.get_comics_from_collection(buf)
                self.assertEqual([c[0] for c in comics], ['Good', 'Dot', 'Hash'])
                for comic in comics:
                    with open(comic[1], 'rb') as f:
                        self.assertEqual(f.read(), b'good')
                shutil.rmtree(os.path.dirname(os.path.dirname(comics[0][1])), ignore_errors=True)

        def test_collection_metadata(self) -> None:
            from calibre.ebooks.metadata.meta import get_metadata
            from calibre.utils.seven_zip import open_archive

            def zipped(files: dict[str, bytes], comment: bytes = b'') -> bytes:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, 'w') as zf:
                    for name, data in files.items():
                        zf.writestr(name, data)
                    zf.comment = comment
                return buf.getvalue()

            def seven_zipped(files: dict[str, bytes]) -> bytes:
                buf = io.BytesIO()
                with open_archive(buf, 'w') as zf:
                    for name, data in files.items():
                        zf.writestr(data, name)
                return buf.getvalue()

            def rarred(files: dict[str, bytes]) -> bytes:
                # An uncompressed RAR 4 file, as there is no library to create RAR files
                def block(header: bytes) -> bytes:
                    return struct.pack('<H', zlib.crc32(header) & 0xFFFF) + header

                ans = b'Rar!\x1a\x07\x00' + block(struct.pack('<BHHHI', 0x73, 0, 13, 0, 0))
                for name, data in files.items():
                    n, size = name.encode(), len(data)
                    fields = (0x74, 0x8000, 32 + len(n), size, size, 3, zlib.crc32(data), 0x58210000, 20, 0x30, len(n), 0o100644)
                    ans += block(struct.pack('<BHHIIBIIBBHI', *fields) + n) + data
                return ans

            def read(data: bytes, ftype: str = 'cbc') -> Metadata:
                return get_metadata(io.BytesIO(data), ftype, force_read_metadata=True)

            # Stored out of order, the cover is the first page by name
            pages = {'p2.png': b'second', 'p1.png': b'cover'}
            info = b'{"ComicBookInfo/1.0": {"title": "Issue", "series": "Series", "publisher": "Publisher", "credits": [{"role": "Writer", "person": "Who"}]}}'
            cbz = zipped(pages, info)

            for ftype, comic in (('cbz', cbz), ('cbr', rarred(pages)), ('cb7', seven_zipped(pages))):
                with self.subTest(ftype=ftype):
                    self.assertEqual(read(comic, ftype).cover_data, ('png', b'cover'))
                    collection = zipped({'comics.txt': f'one.{ftype}:Chapter One'.encode(), f'one.{ftype}': comic})
                    self.assertEqual(read(collection).cover_data, ('png', b'cover'))

            for txt, member in (
                (b'one.cbz', 'one.cbz'),
                (b'\xef\xbb\xbfone.cbz:Chapter One', 'one.cbz'),
                ('one.cbz:Chapter One'.encode('utf-16'), 'one.cbz'),
                (b'\n  one.cbz  \n', 'one.cbz'),
                (b'missing.cbz\none.cbz', 'one.cbz'),
                (b'a#1.cbz', 'a_1.cbz'),
                (b'sub\\one.cbz', 'sub/one.cbz'),
                (b'./one.cbz', 'one.cbz'),
                (b'.\\sub\\.\\one.cbz', 'sub/one.cbz'),
                (b'./sub//a#1.cbz', 'sub/a_1.cbz'),
                (b'one.cbz', './one.cbz'),
            ):
                with self.subTest(comics_txt=txt):
                    mi = read(zipped({'comics.txt': txt, member: cbz}))
                    self.assertEqual(mi.cover_data, ('png', b'cover'))
                    self.assertEqual((mi.series, mi.publisher), ('Series', 'Publisher'))
                    self.assertNotEqual(mi.title, 'Issue')
                    self.assertNotIn('Who', mi.authors)

    return unittest.defaultTestLoader.loadTestsFromTestCase(ComicCollectionTest)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
