# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

import os
from typing import IO, TYPE_CHECKING

from calibre import CurrentDir
from calibre.ptempfile import TemporaryDirectory
from calibre.utils import StreamOrPath
from calibre.utils.zipfile import ZipFile

if TYPE_CHECKING:
    from calibre.ebooks.metadata.book.base import Metadata


def get_metadata(stream: IO[bytes]) -> Metadata:
    from calibre.ebooks.metadata import MetaInformation
    from calibre.ebooks.metadata.archive import fname_ok, is_comic
    from calibre.ebooks.metadata.meta import get_metadata

    stream_type = None
    zf = ZipFile(stream, 'r')
    names = zf.namelist()
    if is_comic(names):
        # Is probably a comic
        return get_metadata(stream, 'cbz')
    if not any(map(fname_ok, names)):
        # An empty archive or one containing only junk, there is nothing to read
        return MetaInformation(None, None)

    for f in names:
        stream_type = os.path.splitext(f)[1].lower()
        if stream_type:
            stream_type = stream_type[1:]
            if stream_type in (
                'lit',
                'opf',
                'prc',
                'mobi',
                'fb2',
                'epub',
                'rb',
                'imp',
                'pdf',
                'lrf',
                'azw',
                'azw1',
                'azw3',
            ):
                with TemporaryDirectory() as tdir:
                    with CurrentDir(tdir):
                        path = zf.extract(f)
                        with open(path, 'rb') as f:
                            mi = get_metadata(f, stream_type)
                        if stream_type == 'opf' and mi.application_id is None:
                            try:
                                # zip archive opf files without an application_id were assumed not to have a cover
                                # reparse the opf and if cover exists read its data from zip archive for the metadata
                                nmi = zip_opf_metadata(path, zf)
                                nmi.timestamp = None
                                return nmi
                            except Exception:
                                pass
                        mi.timestamp = None
                        return mi
    raise ValueError('No ebook found in ZIP archive ({})'.format(os.path.basename(getattr(stream, 'name', '') or '<stream>')))


def zip_opf_metadata(opfpath: str, zf: ZipFile) -> Metadata:
    from calibre.ebooks.metadata.opf2 import OPF
    from calibre.utils.imghdr import what

    with StreamOrPath(opfpath, 'rb') as f:
        opfpath = getattr(f, 'name', os.getcwd())
        opf = OPF(f, os.path.dirname(opfpath))
    mi = opf.to_book_metadata()
    if opf.languages_are_fallback:
        # The language is a guess, as in an archive created by the HTML2ZIP plugin
        mi.languages = []
    if mi.cover:
        # The working directory is the root of the extracted archive. OPF
        # has resolved the cover relative to the package, including subfolders.
        covername = os.path.relpath(mi.cover).replace(os.sep, '/')
        mi.cover = None
        if covername in zf.namelist():
            data = zf.read(covername)
            # An XHTML cover page can contain an inline SVG.
            fmt = what(None, data)
            if fmt and (fmt != 'svg' or covername.lower().endswith('.svg')):
                mi.cover_data = (fmt, data)
    return mi
