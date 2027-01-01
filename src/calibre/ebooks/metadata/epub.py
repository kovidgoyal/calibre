#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

"""Read meta information from epub files"""

import io
import os
import posixpath
from contextlib import closing, contextmanager, suppress
from typing import IO, TYPE_CHECKING

from calibre import CurrentDir
from calibre.ebooks.metadata.opf import get_metadata as get_metadata_from_opf
from calibre.ebooks.metadata.opf import set_metadata as set_metadata_opf
from calibre.ebooks.metadata.opf2 import OPF
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.filenames import is_existing_subpath, normalize_archive_name
from calibre.utils.imghdr import what as what_image_type
from calibre.utils.localunzip import LocalZipFile
from calibre.utils.xml_parse import safe_xml_fromstring
from calibre.utils.zipfile import BadZipfile, ZipFile, safe_replace

if TYPE_CHECKING:
    import unittest
    from collections.abc import Callable, Collection, Generator, Iterator

    from calibre.ebooks.metadata.book.base import Metadata


class EPubException(Exception):
    pass


class OCFException(EPubException):
    pass


class ContainerException(OCFException):
    pass


class Container(dict):
    def __init__(self, stream: IO[bytes] | None = None, file_exists: Callable[[str], bool | None] | None = None) -> None:
        if not stream:
            return
        container = safe_xml_fromstring(stream.read())
        if container.get('version', None) != '1.0':
            raise EPubException('unsupported version of OCF')
        rootfiles = container.xpath('./*[local-name()="rootfiles"]')
        if not rootfiles:
            raise EPubException('<rootfiles/> element missing')
        for rootfile in rootfiles[0].xpath('./*[local-name()="rootfile"]'):
            mt, fp = rootfile.get('media-type'), rootfile.get('full-path')
            if not mt or not fp:
                raise EPubException('<rootfile/> element malformed')

            if file_exists and not file_exists(fp):
                # The path can have redundant components, as in ./OEBPS/content.opf
                fp = normalize_archive_name(fp)
                if not file_exists(fp):
                    # Some Kobo epubs have multiple rootfile entries, but only one
                    # exists.  Ignore the ones that don't exist.
                    continue
            if mt not in self:
                self[mt] = fp


class OCF:
    MIMETYPE = 'application/epub+zip'
    CONTAINER_PATH = 'META-INF/container.xml'
    ENCRYPTION_PATH = 'META-INF/encryption.xml'

    def __init__(self) -> None:
        raise NotImplementedError('Abstract base class')


class Encryption:
    OBFUSCATION_ALGORITHMS = frozenset(['http://ns.adobe.com/pdf/enc#RC', 'http://www.idpf.org/2008/embedding'])

    def __init__(self, raw: bytes | None) -> None:
        self.root = safe_xml_fromstring(raw) if raw else None
        self.entries: dict[str, str] = {}
        if self.root is not None:
            for em in self.root.xpath('descendant::*[contains(name(), "EncryptionMethod")]'):
                algorithm = em.get('Algorithm', '')
                cr = em.getparent().xpath('descendant::*[contains(name(), "CipherReference")]')
                if cr:
                    uri = cr[0].get('URI', '')
                    if uri and algorithm:
                        self.entries[uri] = algorithm

    def is_encrypted(self, uri: str) -> bool:
        algo = self.entries.get(uri, None)
        return algo is not None and algo not in self.OBFUSCATION_ALGORITHMS


class OCFReader(OCF):
    root: str

    def open(self, name: str) -> IO[bytes]:
        raise NotImplementedError()

    def __init__(self) -> None:
        try:
            mimetype = self.read_bytes('mimetype').decode('utf-8').rstrip()
            if mimetype != OCF.MIMETYPE:
                print('WARNING: Invalid mimetype declaration', mimetype)
        except Exception:
            print("WARNING: Epub doesn't contain a valid mimetype declaration")

        try:
            with closing(self.open(OCF.CONTAINER_PATH)) as f:
                self.container = Container(f, self.exists)
        except KeyError:
            raise EPubException('missing OCF container.xml file')
        opf_path = self.container.get(OPF.MIMETYPE)
        if not opf_path:
            raise EPubException('missing OPF package file entry in container')
        self.opf_path: str = opf_path
        self._opf_cached: OPF | None = None
        self._encryption_meta_cached: Encryption | None = None

    @property
    def opf(self) -> OPF:
        if self._opf_cached is None:
            try:
                with closing(self.open(self.opf_path)) as f:
                    self._opf_cached = OPF(f, self.root, populate_spine=False)
            except KeyError:
                raise EPubException('missing OPF package file')
        return self._opf_cached

    @property
    def encryption_meta(self) -> Encryption:
        if self._encryption_meta_cached is None:
            try:
                self._encryption_meta_cached = Encryption(self.read_bytes(self.ENCRYPTION_PATH))
            except Exception:
                self._encryption_meta_cached = Encryption(None)
        return self._encryption_meta_cached

    def read_bytes(self, name: str) -> bytes:
        return self.open(name).read()

    def exists(self, path: str) -> bool | None:
        try:
            self.open(path).close()
            return True
        except OSError:
            return False


class OCFZipReader(OCFReader):
    def __init__(self, stream: LocalZipFile | ZipFile | IO[bytes], mode: str = 'r', root: str | None = None) -> None:
        if isinstance(stream, (LocalZipFile, ZipFile)):
            self.archive = stream
        else:
            try:
                self.archive = ZipFile(stream, mode=mode)
            except BadZipfile:
                raise EPubException('not a ZIP .epub OCF container')
        if root is not None:
            self.root = root
        else:
            name = getattr(stream, 'name', None)
            if isinstance(name, str) and name:
                self.root = os.path.abspath(os.path.dirname(name))
            else:
                self.root = os.getcwd()
        super().__init__()

    def open(self, name: str) -> IO[bytes]:
        if isinstance(self.archive, LocalZipFile):
            return self.archive.open(name)
        return io.BytesIO(self.archive.read(name))

    def read_bytes(self, name: str) -> bytes:
        return self.archive.read(name)

    def exists(self, path: str) -> bool | None:
        try:
            self.archive.getinfo(path)
            return True
        except KeyError:
            return False


def get_zip_reader(stream: IO[bytes], root: str | None = None) -> OCFZipReader:
    try:
        zf = ZipFile(stream, mode='r')
    except Exception:
        stream.seek(0)
        zf = LocalZipFile(stream)
    return OCFZipReader(zf, root=root)


class OCFDirReader(OCFReader):
    def __init__(self, path: str) -> None:
        self.root = path
        super().__init__()

    def open(self, name: str) -> IO[bytes]:
        return open(os.path.join(self.root, name), 'rb')

    def read_bytes(self, name: str) -> bytes:
        with self.open(name) as f:
            return f.read()


def render_cover(cpage: str | None, zf: ZipFile | LocalZipFile, reader: OCFReader | None = None) -> bytes | None:
    from calibre.ebooks import render_html_svg_workaround
    from calibre.utils.logging import default_log

    if not cpage:
        return
    if reader is not None and reader.encryption_meta.is_encrypted(cpage):
        return

    with TemporaryDirectory('_epub_meta') as tdir:
        with CurrentDir(tdir):
            zf.extractall()
            cpage = os.path.join(tdir, cpage)
            # The cover page href comes from the untrusted OPF, ensure it
            # does not point outside the extracted book (absolute paths, ../
            # or symlinks)
            if not is_existing_subpath(cpage, tdir):
                return

            with suppress(Exception):
                # In the case of manga, the first spine item may be an image
                # already, so treat it as a raster cover.
                file_format = what_image_type(cpage)
                if file_format == 'jpeg':
                    # Only JPEG is allowed since elsewhere we assume raster covers
                    # are JPEG.  In principle we could convert other image formats
                    # but this is already an out-of-spec case that happens to
                    # arise in books from some stores.
                    with open(cpage, 'rb') as source:
                        return source.read()

            return render_html_svg_workaround(cpage, default_log, root=tdir)


epub_allow_rendered_cover = True


@contextmanager
def epub_metadata_settings(allow_rendered_cover: bool = epub_allow_rendered_cover) -> Generator[None]:
    global epub_allow_rendered_cover
    oarc = epub_allow_rendered_cover
    epub_allow_rendered_cover = allow_rendered_cover
    try:
        yield
    finally:
        epub_allow_rendered_cover = oarc


def archive_path(base: str, href: str) -> str:
    """Resolve href, which is relative to the directory base, to the name of a
    file in the archive. As with URLs, .. cannot climb above the root."""
    return posixpath.normpath(posixpath.join('/', base, href)).lstrip('/')


def get_cover(raster_cover: str | None, first_spine_item: str | None, reader: OCFZipReader) -> bytes | None:
    zf = reader.archive

    if raster_cover:
        if reader.encryption_meta.is_encrypted(raster_cover):
            return
        try:
            return reader.read_bytes(raster_cover)
        except Exception:
            pass

    if epub_allow_rendered_cover:
        return render_cover(first_spine_item, zf, reader=reader)


def get_metadata(stream: IO[bytes], extract_cover: bool = True, ftype: str = 'epub') -> Metadata:
    """Return metadata as a :class:`Metadata` object"""
    stream.seek(0)
    reader = get_zip_reader(stream)
    opfbytes = reader.read_bytes(reader.opf_path)
    mi, ver, raster_cover, first_spine_item = get_metadata_from_opf(opfbytes, ftype)
    if extract_cover:
        base = posixpath.dirname(reader.opf_path)
        if raster_cover:
            raster_cover = archive_path(base, raster_cover)
        if first_spine_item:
            first_spine_item = posixpath.normpath(posixpath.join(base, first_spine_item))
        try:
            cdata = get_cover(raster_cover, first_spine_item, reader)
            if cdata is not None:
                mi.cover_data = ('jpg', cdata)
        except Exception:
            import traceback

            traceback.print_exc()
    mi.timestamp = None
    return mi


def get_quick_metadata(stream: IO[bytes], ftype: str = 'epub') -> Metadata:
    return get_metadata(stream, False)


def serialize_cover_data(new_cdata: bytes, cpath: str) -> bytes:
    from calibre.utils.img import save_cover_data_to

    return save_cover_data_to(new_cdata, data_fmt=os.path.splitext(cpath)[1][1:])


def set_metadata(
    stream: IO[bytes],
    mi: Metadata,
    apply_null: bool = False,
    update_timestamp: bool = False,
    force_identifiers: bool = False,
    add_missing_cover: bool = True,
    ftype: str = 'epub',
    null_fields: Collection[str] = (),
) -> None:
    stream.seek(0)
    reader = get_zip_reader(stream, root=os.getcwd())
    new_cdata: bytes | None = None
    try:
        new_cdata = mi.cover_data[1]
        if not new_cdata:
            raise Exception('no cover')
    except Exception:
        try:
            assert mi.cover is not None  # failures are ignored below
            with open(mi.cover, 'rb') as f:
                new_cdata = f.read()
        except Exception:
            pass

    opfbytes, ver, raster_cover = set_metadata_opf(
        reader.read_bytes(reader.opf_path),
        mi,
        cover_prefix=posixpath.dirname(reader.opf_path),
        cover_data=new_cdata,
        apply_null=apply_null,
        update_timestamp=update_timestamp,
        force_identifiers=force_identifiers,
        add_missing_cover=add_missing_cover,
        ftype=ftype,
        null_fields=null_fields,
    )
    cpath = None
    replacements: dict[str, bytes | IO[bytes]] = {}
    if new_cdata and raster_cover:
        try:
            cpath = archive_path(posixpath.dirname(reader.opf_path), raster_cover)
            cover_replacable = not reader.encryption_meta.is_encrypted(cpath) and os.path.splitext(cpath)[1].lower() in ('.png', '.jpg', '.jpeg')
            if cover_replacable:
                replacements[cpath] = serialize_cover_data(new_cdata, cpath)
        except Exception:
            import traceback

            traceback.print_exc()

    if isinstance(reader.archive, LocalZipFile):
        reader.archive.safe_replace(reader.container[OPF.MIMETYPE], opfbytes, extra_replacements=replacements, add_missing=True)
    else:
        safe_replace(stream, reader.container[OPF.MIMETYPE], opfbytes, extra_replacements=replacements, add_missing=True)


def find_tests() -> unittest.TestSuite:
    import unittest

    from calibre.utils.zipfile import ZIP_DEFLATED, ZIP_STORED

    opf = b'''<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:identifier id="id">test-id</dc:identifier><dc:title>Recovery test</dc:title>
<dc:creator>Test Author</dc:creator><dc:language>en</dc:language>
</metadata><manifest/><spine/></package>'''

    def container_xml(*paths: str) -> bytes:
        rootfiles = ''.join(f'<rootfile full-path="{path}" media-type="{OPF.MIMETYPE}"/>' for path in paths)
        return f'<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles>{rootfiles}</rootfiles></container>'.encode()

    def make_epubs(files: dict[str, bytes], compression: int) -> Iterator[tuple[bool, io.BytesIO]]:
        stream = io.BytesIO()
        with ZipFile(stream, 'w') as zf:
            zf.writestr('mimetype', OCF.MIMETYPE.encode(), compression=ZIP_STORED)
            for name, data in files.items():
                zf.writestr(name, data, compression=compression)
            central_directory_offset = stream.tell()
        raw = stream.getvalue()
        for damaged in (False, True):
            # Keep local headers and data intact while removing the central directory.
            yield damaged, io.BytesIO(raw[:central_directory_offset] if damaged else raw)

    class TestEPUBMetadata(unittest.TestCase):
        def test_epub_missing_rootfiles(self) -> None:
            for compression in (ZIP_STORED, ZIP_DEFLATED):
                for paths in (
                    ('OPS/content.opf',),
                    ('missing.opf', 'OPS/content.opf'),
                    ('OPS/content.opf', 'missing.opf'),
                    ('./OPS/content.opf',),
                    ('./missing.opf', 'OPS/.//content.opf'),
                    ('../OPS/content.opf', '/OPS/content.opf', './OPS/content.opf'),
                ):
                    files = {OCF.CONTAINER_PATH: container_xml(*paths), 'OPS/content.opf': opf}
                    for damaged, stream in make_epubs(files, compression):
                        with self.subTest(compression=compression, paths=paths, damaged=damaged):
                            reader = get_zip_reader(stream)
                            self.assertIsInstance(reader.archive, LocalZipFile if damaged else ZipFile)
                            self.assertEqual(reader.opf_path, 'OPS/content.opf')
                            mi = get_metadata(stream, extract_cover=False)
                            self.assertEqual(mi.title, 'Recovery test')
                            self.assertEqual(mi.authors, ['Test Author'])

        def test_epub_missing_container_entries(self) -> None:
            for label, files, msg in (
                ('no container', {'OPS/content.opf': opf}, 'missing OCF container.xml file'),
                ('no opf', {OCF.CONTAINER_PATH: container_xml('missing.opf')}, 'missing OPF package file entry in container'),
            ):
                for damaged, stream in make_epubs(files, ZIP_DEFLATED):
                    with self.subTest(label, damaged=damaged), self.assertRaisesRegex(EPubException, msg):
                        get_zip_reader(stream)

        def test_epub_data_descriptors_without_central_directory(self) -> None:
            from struct import pack
            from zlib import compressobj, crc32

            from calibre.utils.localunzip import DATA_DESCRIPTOR_SIG, HEADER_SIG, local_header_fmt

            def entry(name: str, data: bytes, signed: bool) -> bytes:
                # A deflated entry whose sizes and CRC are only in the data
                # descriptor after it, which may or may not have its optional signature
                c = compressobj(wbits=-15)
                cdata = c.compress(data) + c.flush()
                fname = name.encode()
                header = pack(local_header_fmt, HEADER_SIG, 20, 1 << 3, ZIP_DEFLATED, 0, 0, 0, 0, 0, len(fname), 0)
                desc = (DATA_DESCRIPTOR_SIG if signed else b'') + pack('<LLL', crc32(data), len(cdata), len(data))
                return header + fname + cdata + desc

            mimetype = OCF.MIMETYPE.encode()
            mimetype_entry = pack(local_header_fmt, HEADER_SIG, 20, 0, ZIP_STORED, 0, 0, crc32(mimetype), len(mimetype), len(mimetype), 8, 0)
            mimetype_entry += b'mimetype' + mimetype
            for signed in (False, True):
                with self.subTest(signed=signed):
                    raw = mimetype_entry + entry(OCF.CONTAINER_PATH, container_xml('OPS/content.opf'), signed) + entry('OPS/content.opf', opf, signed)
                    stream = io.BytesIO(raw)
                    reader = get_zip_reader(stream)
                    self.assertIsInstance(reader.archive, LocalZipFile)
                    self.assertEqual(reader.archive.read('OPS/content.opf'), opf)
                    mi = get_metadata(stream, extract_cover=False)
                    self.assertEqual(mi.title, 'Recovery test')

        def test_html_cover_images_confined_to_root(self) -> None:
            from calibre.ebooks import extract_calibre_cover, extract_cover_from_embedded_svg
            from calibre.ptempfile import TemporaryDirectory
            from calibre.utils.logging import default_log

            png = b'\x89PNG\r\n\x1a\n' + b'\0' * 32
            with TemporaryDirectory() as tdir:
                root = os.path.join(tdir, 'book')
                text_dir = os.path.join(root, 'text')
                os.makedirs(os.path.join(root, 'images'))
                os.mkdir(text_dir)
                for path in (os.path.join(tdir, 'secret.png'), os.path.join(root, 'images', 'cover.png')):
                    with open(path, 'wb') as f:
                        f.write(png)
                outside = os.path.join(tdir, 'secret.png').replace(os.sep, '/')

                def html(src: str) -> str:
                    return f'<html><body><img src="{src}" alt="cover"/></body></html>'

                def svg(src: str) -> str:
                    return (
                        '<html xmlns="http://www.w3.org/1999/xhtml"><body><svg xmlns="http://www.w3.org/2000/svg"'
                        f' xmlns:xlink="http://www.w3.org/1999/xlink"><image xlink:href="{src}"/></svg></body></html>'
                    )

                for func, make in ((extract_calibre_cover, html), (extract_cover_from_embedded_svg, svg)):
                    with self.subTest(func=func.__name__):
                        self.assertEqual(func(make('../images/cover.png'), text_dir, default_log, root=root), png)
                        self.assertIsNone(func(make('../../secret.png'), text_dir, default_log, root=root))
                        self.assertIsNone(func(make(outside), text_dir, default_log, root=root))
                        self.assertIsNone(func(make('../images/cover.png'), text_dir, default_log))

                # The text alternative of the image in calibre generated SVG
                # cover pages does not prevent extracting the cover
                titled = svg('../images/cover.png').replace('<image ', '<title>A Book</title><desc>Cover</desc><image ')
                self.assertEqual(extract_cover_from_embedded_svg(titled, text_dir, default_log, root=root), png)
                extra = svg('../images/cover.png').replace('<image ', '<rect width="1"/><image ')
                self.assertIsNone(extract_cover_from_embedded_svg(extra, text_dir, default_log, root=root))

        def test_render_cover_confined_to_root(self) -> None:
            from calibre.ptempfile import TemporaryDirectory

            jpeg = b'\xff\xd8\xff\xe0\0\x10JFIF\0' + b'\0' * 32
            stream = io.BytesIO()
            with ZipFile(stream, 'w') as zf:
                zf.writestr('OPS/cover.jpg', jpeg)
            with TemporaryDirectory() as tdir:
                secret = os.path.join(tdir, 'secret.jpg')
                with open(secret, 'wb') as f:
                    f.write(jpeg)
                zf = ZipFile(stream)
                self.assertEqual(render_cover('OPS/cover.jpg', zf), jpeg)
                self.assertIsNone(render_cover(secret, zf))
                self.assertIsNone(render_cover('../' * 64 + secret.lstrip('/'), zf))
                self.assertIsNone(render_cover('OPS/missing.jpg', zf))

        def test_set_metadata_replaces_relative_cover_path(self) -> None:
            from calibre.ebooks.metadata.book.base import Metadata
            from calibre.utils.img import create_canvas, image_to_data

            old = image_to_data(create_canvas(16, 16, 'red'), fmt='JPEG')
            new = image_to_data(create_canvas(16, 16, 'green'), fmt='JPEG')
            path = 'OPS/content.opf'
            for href, cover, full_path in (
                ('../images/cover.jpg', 'images/cover.jpg', path),
                ('./cover.jpg', 'OPS/cover.jpg', path),
                ('../../images/cover.jpg', 'images/cover.jpg', path),
                ('/images/cover.jpg', 'images/cover.jpg', path),
                ('cover.jpg', 'OPS/cover.jpg', './' + path),
            ):
                item = f'<item id="c" href="{href}" media-type="image/jpeg"/>'
                package = opf.replace(b'</metadata><manifest/>', f'<meta name="cover" content="c"/></metadata><manifest>{item}</manifest>'.encode())
                files = {OCF.CONTAINER_PATH: container_xml(full_path), path: package, cover: old, 'other.jpg': old}
                for damaged, stream in make_epubs(files, ZIP_DEFLATED):
                    with self.subTest(href=href, full_path=full_path, damaged=damaged):
                        mi = Metadata('Cover test', ['Test Author'])
                        mi.cover_data = ('jpg', new)
                        set_metadata(stream, mi)
                        updated = get_metadata(stream)
                        self.assertEqual(updated.title, 'Cover test')
                        self.assertEqual(updated.cover_data, ('jpg', new))
                        with ZipFile(stream, 'r') as zf:
                            self.assertCountEqual(zf.namelist(), ['mimetype', *files])
                            self.assertEqual(zf.read('other.jpg'), old)

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestEPUBMetadata)
