#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import codecs
import io
import math
import os
from contextlib import closing
from posixpath import basename
from typing import IO, TYPE_CHECKING, cast

from calibre.customize import FileTypePlugin
from calibre.utils.localization import _, canonicalize_lang

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from calibre.ebooks.metadata.book.base import Metadata


def is_comic(list_of_names: Iterable[str]) -> bool:
    from calibre.libunzip import comic_exts

    has_pages = False
    for path in list_of_names:
        if not fname_ok(path):
            continue
        name = basename(path.replace('\\', '/')).lower()
        if name in {'comicinfo.xml', 'metroninfo.xml', '.ds_store', 'desktop.ini'} or ('__MACOSX' in path and name.startswith('._')):
            continue
        ext = name.rpartition('.')[2]
        if ext in {'acbf', 'sfv'}:  # comic metadata and checksums
            continue
        if ext not in comic_exts:
            return False
        # Match find_pages(), which also skips renamed __MACOSX folders.
        if '__MACOSX' not in path:
            has_pages = True
    return has_pages


def archive_type(stream: IO[bytes]) -> str | None:
    from calibre.utils.zipfile import stringFileHeader

    try:
        pos = stream.tell()
    except Exception:
        pos = 0
    id_ = stream.read(4)
    ans = None
    if id_ == stringFileHeader:
        ans = 'zip'
    elif id_.startswith(b'Rar'):
        ans = 'rar'
    try:
        stream.seek(pos)
    except Exception:
        pass
    return ans


class KPFExtract(FileTypePlugin):
    name = 'KPF Extract'
    author = 'Kovid Goyal'
    description = _(
        'Extract the source DOCX file from Amazon Kindle Create KPF files. Note this will not contain any edits made in the Kindle Create program itself.'
    )
    file_types = {'kpf'}
    supported_platforms = ['windows', 'osx', 'linux']
    on_import = True

    def run(self, path_to_ebook: str) -> str:
        from calibre.utils.zipfile import ZipFile

        with ZipFile(path_to_ebook, 'r') as zf:
            fnames = zf.namelist()
            candidates = [x for x in fnames if x.lower().endswith('.docx')]
            if not candidates:
                return path_to_ebook
            of = self.temporary_file('_kpf_extract.docx')
            with closing(of):
                of.write(zf.read(candidates[0]))
        return of.name


class RAR:
    def __init__(self, archive: str | IO[bytes]) -> None:
        self.archive = archive

    def close(self) -> None:
        pass

    def namelist(self) -> list[str]:
        from calibre.utils.unrar import names

        return list(names(self.archive))

    def read(self, fname: str) -> bytes:
        from calibre.utils.unrar import extract_member

        res = extract_member(self.archive, match=None, name=fname)
        if res is None:
            raise KeyError(f'There is no file named {fname} in the archive')
        return res[1]


class SevenZip:
    def __init__(self, archive: str | IO[bytes]) -> None:
        from py7zr import SevenZipFile

        self.zf = SevenZipFile(archive, 'r')

    def namelist(self) -> list[str]:
        return list(self.zf.getnames())

    def close(self) -> None:
        self.zf.close()

    def read(self, fname: str) -> bytes:
        from py7zr import WriterFactory

        class MemoryFactory(WriterFactory):
            def __init__(self) -> None:
                self.buffers: dict[str, io.BytesIO] = {}

            def create(self, filename: str) -> io.BytesIO:  # ty: ignore[incompatible-method-override] BytesIO is duck type compatible with Py7zIO
                # Create an in-memory BytesIO stream for the file
                self.buffers[filename] = io.BytesIO()
                return self.buffers[filename]

        factory = MemoryFactory()
        self.zf.extract(targets=[fname], factory=factory)
        target_buffer: io.BytesIO = factory.buffers[fname]
        target_buffer.seek(0)
        return target_buffer.getvalue()


def fname_ok(fname: str) -> bool:
    fname = fname.replace('\\', '/')
    bn = basename(fname).lower()
    if bn == 'thumbs.db':
        return False
    if '.' not in bn:
        return False
    if bn.rpartition('.')[-1] in {'diz', 'nfo'}:
        return False
    if '__MACOSX' in fname.split('/'):
        return False
    return True


class ArchiveExtract(FileTypePlugin):
    name = 'Archive Extract'
    author = 'Kovid Goyal'
    description = _('Extract common e-book formats from archive files (ZIP/RAR/7z). Also try to autodetect if they are actually CBZ/CBR/CB7 files.')
    file_types = {'zip', 'rar', '7z'}
    supported_platforms = ['windows', 'osx', 'linux']
    on_import = True

    def run(self, path_to_ebook: str) -> str:
        import shutil

        q = path_to_ebook.lower()
        if q.endswith('.rar'):
            comic_ext = 'cbr'
            zf = RAR(path_to_ebook)
        elif q.endswith('.7z'):
            comic_ext = 'cb7'
            zf = SevenZip(path_to_ebook)
        else:
            from calibre.utils.zipfile import ZipFile

            zf = ZipFile(path_to_ebook, 'r')
            comic_ext = 'cbz'

        with closing(zf):
            fnames = zf.namelist()
            fnames = list(filter(fname_ok, fnames))
            if is_comic(fnames):
                of = self.temporary_file('_archive_extract.' + comic_ext)
                with closing(of), open(path_to_ebook, 'rb') as f:
                    shutil.copyfileobj(f, of)
                return of.name
            if len(fnames) > 1 or not fnames:
                return path_to_ebook
            fname = fnames[0]
            ext = os.path.splitext(fname)[1][1:]
            if ext.lower() not in {
                'lit',
                'txt',
                'md',
                'markdown',
                'epub',
                'mobi',
                'prc',
                'rtf',
                'pdf',
                'mp3',
                'pdb',
                'azw',
                'azw1',
                'azw3',
                'fb2',
                'docx',
                'doc',
                'odt',
            }:
                return path_to_ebook

            of = self.temporary_file('_archive_extract.' + ext)
            with closing(of):
                of.write(zf.read(fname))
            return of.name


def parse_comics_txt(raw: bytes) -> Iterator[tuple[str, str]]:
    """
    Yield (name, title) for every comic listed in the comics.txt file of a comic
    collection (CBC). The title is empty if not specified.
    """
    is_utf16 = raw.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE))
    for line in raw.decode('utf-16' if is_utf16 else 'utf-8-sig').splitlines():
        line = line.strip()
        if line:
            name, title = line.partition(':')[::2]
            yield name, title


def first_comic_in_collection(raw_comics_txt: bytes, member_names: Iterable[str]) -> str:
    """Return the name of the archive member for the first comic listed in comics.txt that is present in the collection"""

    def normalize(name: str) -> str:
        # Remove . and empty components, except that absolute paths are left
        # as is, since they do not refer to files in the collection
        name = name.replace('\\', '/')
        return name if name.startswith('/') else '/'.join(x for x in name.split('/') if x not in ('', '.'))

    members = {normalize(x): x for x in member_names if not x.endswith('/')}
    for name, title in parse_comics_txt(raw_comics_txt):
        name = normalize(name)
        # For backwards compatibility, also accept names with # replaced by _
        for candidate in (name, name.replace('#', '_')):
            if candidate in members:
                return members[candidate]
    raise ValueError('No comic listed in comics.txt was found in the comic collection')


def comic_text(value: object) -> str:
    # The values in a comic comment can be of any type, numbers are common
    # for things such as titles
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ''


def comic_number(value: object) -> float | None:
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        try:
            ans = float(value)
        except ValueError, OverflowError:
            return None
        if math.isfinite(ans):
            return ans
    return None


def get_comic_book_info(d: Mapping[str, object], mi: Metadata, series_index: str = 'volume') -> None:
    # See http://code.google.com/p/comicbookinfo/wiki/Example
    series = comic_text(d.get('series'))
    if series:
        mi.series = series
        si = d.get(series_index)
        if si is None:
            si = d.get('issue' if series_index == 'volume' else 'volume')
        if si is not None:
            index = comic_number(si)
            mi.series_index = 1 if index is None else index
    lang = canonicalize_lang(comic_text(d.get('language')))
    if lang:
        mi.languages = [lang]
    rating = comic_number(d.get('rating'))
    if rating is not None and rating > -1:
        mi.rating = rating
    for x in ('title', 'publisher'):
        y = comic_text(d.get(x))
        if y:
            setattr(mi, x, y)
    tags = d.get('tags')
    if isinstance(tags, str):
        tags = tags.split(',')
    if isinstance(tags, list):
        tags = [t for t in map(comic_text, tags) if t]
        if tags:
            mi.tags = tags
    authors: list[str] = []
    credits = d.get('credits')
    for credit in credits if isinstance(credits, list) else ():
        if isinstance(credit, dict) and credit.get('role') in ('Writer', 'Artist', 'Cartoonist', 'Creator'):
            x = comic_text(credit.get('person'))
            if x:
                x = ' '.join(reversed(x.split(', ')))
                authors.append(x)
    if authors:
        mi.authors = authors
    comments = comic_text(d.get('comments'))
    if comments:
        mi.comments = comments
    puby = comic_number(d.get('publicationYear'))
    if puby is not None:
        from datetime import date

        from calibre.utils.date import parse_only_date

        pubm = comic_number(d.get('publicationMonth'))
        try:
            dt = date(int(puby), 6 if pubm is None else int(pubm), 15)
            dt = parse_only_date(str(dt))
            mi.pubdate = dt
        except Exception:
            pass


def parse_comic_comment(comment: str | bytes, series_index: str = 'volume') -> Metadata:
    # See http://code.google.com/p/comicbookinfo/wiki/Example
    import json

    from calibre.ebooks.metadata import MetaInformation

    mi = MetaInformation(None, None)
    m = json.loads(comment)
    if isinstance(m, dict):
        for cat in m:
            if cat.startswith('ComicBookInfo'):
                if isinstance(m[cat], dict):
                    get_comic_book_info(m[cat], mi, series_index=series_index)
                break
    return mi


def get_comic_metadata(stream: IO[bytes], stream_type: str, series_index: str = 'volume') -> Metadata:
    comment = None
    if stream_type == 'cbz':
        from calibre.utils.zipfile import ZipFile

        zf = ZipFile(stream)
        comment = zf.comment
    elif stream_type == 'cbr':
        from calibre.utils.unrar import comment as get_comment

        comment = get_comment(stream)

    return parse_comic_comment(comment or b'{}', series_index=series_index)


def get_comic_images(path: str, tdir: str, first: int = 1, last: int = 0) -> int:  # first and last use 1 based indexing
    from functools import partial

    with open(path, 'rb') as f:
        fmt = archive_type(f)
        if fmt not in ('zip', 'rar'):
            return 0
    items: dict = {}
    if fmt == 'rar':
        from calibre.utils.unrar import headers

        for h in headers(path):
            items[h['filename']] = partial(h.get, 'file_time', 0)
    else:
        from zipfile import ZipFile

        with ZipFile(path) as zf:
            for i in zf.infolist():
                items[i.filename] = partial(getattr, i, 'date_time')
    from calibre.ebooks.comic.input import find_pages

    pages = find_pages(items)
    if last <= 0:
        last = len(pages)
    pages = pages[first - 1 : last]

    def make_filename(num: int, ext: str) -> str:
        return f'{num:08d}{ext}'

    if fmt == 'rar':
        all_pages = {p: i + first for i, p in enumerate(pages)}
        from calibre.utils.unrar import extract_members

        current = None

        def callback(x: dict[str, object] | bytes | bool) -> bool | None:
            nonlocal current
            if isinstance(x, dict):
                if current is not None:
                    current.close()
                fname = cast('str', x['filename'])  # the filename in an unrar header is a str
                if fname in all_pages:
                    ext = os.path.splitext(fname)[1]
                    num = all_pages[fname]
                    current = open(os.path.join(tdir, make_filename(num, ext)), 'wb')  # ruff: ignore[open-file-without-context-manager]
                    return True
                return False
            if isinstance(x, bytes):
                assert current is not None
                current.write(x)

        extract_members(path, callback)
        if current is not None:
            current.close()
    else:
        import shutil

        with ZipFile(path) as zf:
            for i, name in enumerate(pages):
                num = i + first
                ext = os.path.splitext(name)[1]
                with open(os.path.join(tdir, make_filename(num, ext)), 'wb') as dest, zf.open(name) as src:
                    shutil.copyfileobj(src, dest)
    return len(pages)
