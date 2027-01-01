# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

import collections
import os
from typing import IO, TYPE_CHECKING, cast

import regex

from calibre.constants import filesystem_encoding
from calibre.customize.ui import get_file_type_metadata, set_file_type_metadata
from calibre.ebooks.metadata import MetaInformation, string_to_authors
from calibre.ebooks.metadata.opf2 import OPF
from calibre.utils import StreamOrPath
from calibre.utils.config import prefs
from calibre.utils.filenames import is_existing_subpath
from calibre.utils.localization import _

if TYPE_CHECKING:
    import re
    import unittest
    from collections.abc import Callable

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ptempfile import PersistentTemporaryFile

# The priorities for loading metadata from different file types
# Higher values should be used to update metadata from lower values
METADATA_PRIORITIES = collections.defaultdict(int)
for i, ext in enumerate((
    'html',
    'htm',
    'xhtml',
    'xhtm',
    'rtf',
    'fb2',
    'pdf',
    'prc',
    'odt',
    'epub',
    'lit',
    'lrx',
    'lrf',
    'mobi',
    'azw',
    'azw3',
    'azw1',
    'rb',
    'imp',
    'snb',
)):
    METADATA_PRIORITIES[ext] = i + 1


# Formats whose metadata is only a cover rendered from their first page, which
# a cover from any other format of the book is better than
PAGE_COVER_FORMATS = frozenset(('djvu', 'djv'))


def path_to_ext(path: str) -> str:
    return os.path.splitext(path)[1][1:].lower()


def metadata_from_formats(formats: list[str], force_read_metadata: bool = False, pattern: re.Pattern[str] | None = None) -> Metadata:
    try:
        return _metadata_from_formats(formats, force_read_metadata, pattern)
    except Exception:
        mi = metadata_from_filename(list(iter(formats))[0], pat=pattern)
        if not mi.authors:
            mi.authors = [_('Unknown')]
        return mi


def _metadata_from_formats(formats: list[str], force_read_metadata: bool = False, pattern: re.Pattern[str] | None = None) -> Metadata:
    mi = MetaInformation(None, None)
    formats.sort(key=lambda x: (path_to_ext(x) in PAGE_COVER_FORMATS, METADATA_PRIORITIES[path_to_ext(x)]))
    extensions = list(map(path_to_ext, formats))
    if 'opf' in extensions:
        opf = formats[extensions.index('opf')]
        mi2 = opf_metadata(opf)
        if mi2 is not None and mi2.title:
            return mi2

    for path, ext in zip(formats, extensions):
        if ext in PAGE_COVER_FORMATS and mi.cover_data[-1]:
            continue
        with open(path, 'rb') as stream:
            try:
                newmi = get_metadata(
                    stream,
                    stream_type=ext,
                    use_libprs_metadata=True,
                    force_read_metadata=force_read_metadata,
                    pattern=pattern,
                )
                mi.smart_update(newmi)
            except Exception:
                continue
            if getattr(mi, 'application_id', None) is not None:
                return mi

    if not mi.title:
        mi.title = _('Unknown')
    if not mi.authors:
        mi.authors = [_('Unknown')]

    return mi


def get_metadata(
    stream: IO[bytes],
    stream_type: str | None = 'lrf',
    use_libprs_metadata: bool = False,
    force_read_metadata: bool = False,
    pattern: re.Pattern[str] | None = None,
) -> Metadata:
    pos = 0
    if hasattr(stream, 'tell'):
        pos = stream.tell()
    try:
        return _get_metadata(stream, stream_type, use_libprs_metadata, force_read_metadata, pattern)
    finally:
        if hasattr(stream, 'seek'):
            stream.seek(pos)


def _get_metadata(
    stream: IO[bytes],
    stream_type: str | None,
    use_libprs_metadata: bool,
    force_read_metadata: bool = False,
    pattern: re.Pattern[str] | None = None,
) -> Metadata:
    if stream_type:
        stream_type = stream_type.lower()
    if stream_type in ('html', 'htm', 'xhtml', 'xhtm', 'xml'):
        stream_type = 'html'
    if stream_type in ('mobi', 'prc', 'azw'):
        stream_type = 'mobi'
    if stream_type in ('odt', 'ods', 'odp', 'odg', 'odf'):
        stream_type = 'odt'

    opf = None
    if hasattr(stream, 'name'):
        c = os.path.splitext(stream.name)[0] + '.opf'
        if os.access(c, os.R_OK):
            opf = opf_metadata(os.path.abspath(c))

    if use_libprs_metadata and getattr(opf, 'application_id', None) is not None:
        assert opf is not None  # getattr(None, 'application_id', None) is None
        return opf

    name = os.path.basename(getattr(stream, 'name', ''))
    # The fallback pattern matches the default filename format produced by calibre
    base = metadata_from_filename(
        name,
        pat=pattern,
        fallback_pat=regex.compile(r'^(?P<title>.+) - (?P<author>[^-]+)$', flags=regex.UNICODE | regex.VERSION1 | regex.FULLCASE),
    )
    if not base.authors:
        base.authors = [_('Unknown')]
    if not base.title:
        base.title = _('Unknown')
    mi = MetaInformation(None, None)
    if force_read_metadata or prefs['read_file_metadata']:
        mi = get_file_type_metadata(stream, stream_type or '')
        # Never return a cover path read from the file, see get_file_type_metadata()
        mi.cover = None
    base.smart_update(mi)
    if opf is not None:
        base.smart_update(opf)

    return base


def set_metadata(
    stream: IO[bytes] | PersistentTemporaryFile,
    mi: Metadata,
    stream_type: str | None = 'lrf',
    report_error: Callable[[Metadata, str, str], object] | None = None,
) -> None:
    if stream_type:
        stream_type = stream_type.lower()
    # PersistentTemporaryFile is a file like object
    set_file_type_metadata(cast('IO[bytes]', stream), mi, stream_type or '', report_error=report_error)


def compile_filename_pattern(pat: str) -> re.Pattern[str]:
    """Compile a regular expression for reading metadata from file names,
    using the same rules when testing the expression and when adding books.
    Raises regex.error if the expression is invalid."""
    try:
        return regex.compile(pat, flags=regex.UNICODE | regex.VERSION1 | regex.FULLCASE)
    except regex.error:
        return regex.compile(pat, flags=regex.UNICODE | regex.VERSION0 | regex.FULLCASE)


def metadata_from_filename(
    name: str | bytes, pat: re.Pattern[str] | None = None, fallback_pat: re.Pattern[str] | None = None, swap_author_names: bool | None = None
) -> Metadata:
    """If swap_author_names is None, the value from the preferences is used"""
    if swap_author_names is None:
        swap_author_names = bool(prefs['swap_author_names'])
    if isinstance(name, bytes):
        name = name.decode(filesystem_encoding, 'replace')
    name = name.rpartition('.')[0]
    mi = MetaInformation(None, None)
    if pat is None:
        try:
            pat = compile_filename_pattern(prefs.get('filename_pattern'))
        except Exception:
            pat = regex.compile(r'(?P<title>.+) - (?P<author>[^_]+)', flags=regex.UNICODE | regex.VERSION0 | regex.FULLCASE)

    name = name.replace('_', ' ')
    match = pat.search(name)
    if match is None and fallback_pat is not None:
        match = fallback_pat.search(name)
    if match is not None:
        try:
            mi.title = match.group('title')
        except IndexError:
            pass
        try:
            au = match.group('author')
            aus = string_to_authors(au)
            if aus:
                mi.authors = aus
                if swap_author_names and mi.authors:

                    def swap(a: str) -> str:
                        if ',' in a:
                            parts = a.split(',', 1)
                        else:
                            parts = a.split(None, 1)
                        if len(parts) > 1:
                            t = parts[-1]
                            parts = parts[:-1]
                            parts.insert(0, t)
                        return ' '.join(x.strip() for x in parts).strip()

                    mi.authors = [swap(x) for x in mi.authors]
        except IndexError, ValueError:
            pass
        try:
            mi.series = match.group('series')
        except IndexError:
            pass
        try:
            si = match.group('series_index')
            mi.series_index = float(si)
        except IndexError, ValueError, TypeError:
            pass
        try:
            si = match.group('isbn')
            mi.isbn = si
        except IndexError, ValueError:
            pass
        try:
            publisher = match.group('publisher')
            mi.publisher = publisher
        except IndexError, ValueError:
            pass
        try:
            pubdate = match.group('published')
            if pubdate:
                from calibre.utils.date import parse_only_date

                mi.pubdate = parse_only_date(pubdate)
        except Exception:
            pass
        try:
            comments = match.group('comments')
            mi.comments = comments
        except IndexError, ValueError:
            pass

    if mi.is_null('title'):
        mi.title = name
    return mi


def opf_cover_path(mi: Metadata, opfpath: str) -> str | None:
    """Return the path to the cover referenced by an OPF file read with
    calibre.ebooks.metadata.opf.get_metadata(), relative to the directory
    containing the OPF file, or None if there is no such cover or it is outside
    that directory."""
    if not mi.cover:
        return None
    # The OPF resolves paths relative to the current directory
    base = os.path.dirname(os.path.abspath(opfpath))
    cpath = os.path.join(base, os.path.relpath(mi.cover, os.getcwd()))
    return cpath if is_existing_subpath(cpath, base) else None


def opf_metadata(opfpath: str | IO[bytes]) -> Metadata | None:
    try:
        with StreamOrPath(opfpath, 'rb') as f:
            opfpath = getattr(f, 'name', os.getcwd())
            opf = OPF(f, os.path.dirname(opfpath))
            if opf.application_id is not None:
                mi = opf.to_book_metadata()
                if hasattr(opf, 'cover') and opf.cover:
                    base = os.path.dirname(opfpath)
                    cpath = os.path.join(base, opf.cover)
                    # Only read covers inside the OPF's directory, to prevent
                    # a malicious OPF from reading arbitrary files
                    if is_existing_subpath(cpath, base) and os.access(cpath, os.R_OK):
                        fmt = cpath.rpartition('.')[-1]
                        with open(cpath, 'rb') as f:
                            data = f.read()
                        mi.cover_data = (fmt, data)
                # The path in the OPF is not confined, only the cover_data read above is
                mi.cover = None
                return mi
    except Exception:
        import traceback

        traceback.print_exc()


def forked_read_metadata(original_path: str, tdir: str) -> None:
    from calibre.ebooks.metadata.opf2 import metadata_to_opf
    from calibre.ebooks.metadata.worker import run_import_plugins
    from calibre.utils.filenames import make_long_path_useable

    path = run_import_plugins((original_path,), os.getpid(), tdir)[0]
    if path != original_path:
        with open(os.path.join(tdir, 'file_changed_by_plugins'), 'w') as f:
            f.write(os.path.abspath(path))
    with open(make_long_path_useable(path), 'rb') as f:
        fmt = os.path.splitext(path)[1][1:].lower()
        f.seek(0, 2)
        sz = f.tell()
        with open(os.path.join(tdir, 'size.txt'), 'wb') as s:
            s.write(str(sz).encode('ascii'))
        f.seek(0)
        mi = get_metadata(f, fmt)
    if mi.cover_data[1]:
        with open(os.path.join(tdir, 'cover.jpg'), 'wb') as f:
            f.write(mi.cover_data[1])
        mi.cover_data = (None, None)
        mi.cover = 'cover.jpg'
    opf = metadata_to_opf(mi, default_lang='und')
    with open(os.path.join(tdir, 'metadata.opf'), 'wb') as f:
        f.write(opf)


def find_tests() -> unittest.TestSuite:
    import unittest

    class MetadataFromFilenameTest(unittest.TestCase):
        def test_swap_author_names(self) -> None:
            pat = regex.compile(r'(?P<title>.+) - (?P<author>[^_]+)')

            def authors(name: str) -> list[str]:
                return metadata_from_filename(name, pat, swap_author_names=True).authors

            self.assertEqual(authors('Title - Smith, John.epub'), ['John Smith'])
            self.assertEqual(authors('Title - Smith, John & Doe, Jane.epub'), ['John Smith', 'Jane Doe'])
            self.assertEqual(authors('Title - Smith,John.epub'), ['John Smith'])

    return unittest.defaultTestLoader.loadTestsFromTestCase(MetadataFromFilenameTest)
