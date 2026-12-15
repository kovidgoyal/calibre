# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

"""Read meta information from PDF files"""

import os
import re
import shutil
import subprocess
from functools import partial
from typing import IO, TYPE_CHECKING

from calibre import prints
from calibre.constants import iswindows
from calibre.ebooks.metadata import MetaInformation, check_doi, check_isbn, string_to_authors
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.ipc.simple_worker import WorkerError, fork_job
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Collection

    from calibre.ebooks.metadata.book.base import Metadata


def get_tools() -> tuple[str, str]:
    from calibre.ebooks.pdf.pdftohtml import PDFTOHTML

    base = os.path.dirname(PDFTOHTML)
    suffix = '.exe' if iswindows else ''
    pdfinfo = os.path.join(base, 'pdfinfo') + suffix
    pdftoppm = os.path.join(base, 'pdftoppm') + suffix
    return pdfinfo, pdftoppm


def check_output(*a: str) -> bytes:
    from calibre.ebooks.pdf.pdftohtml import creationflags

    return subprocess.check_output(list(a), creationflags=creationflags)


def check_call(*a: str) -> None:
    from calibre.ebooks.pdf.pdftohtml import creationflags

    subprocess.check_call(list(a), creationflags=creationflags)


def read_info(outputdir: str, get_cover: bool) -> dict[str, str | bytes] | None:
    """Read info dict and cover from a pdf file named src.pdf in outputdir.
    Note that this function changes the cwd to outputdir and is therefore not
    thread safe. Run it using fork_job. This is necessary as there is no safe
    way to pass unicode paths via command line arguments. This also ensures
    that if poppler crashes, no stale file handles are left for the original
    file, only for src.pdf."""
    os.chdir(outputdir)
    pdfinfo, pdftoppm = get_tools()
    ans: dict[str, str | bytes] = {}

    try:
        raw = check_output(pdfinfo, '-enc', 'UTF-8', '-isodates', 'src.pdf')
    except subprocess.CalledProcessError as e:
        prints(f'pdfinfo errored out with return code: {e.returncode}')
        return None
    try:
        info_raw = raw.decode('utf-8')
    except UnicodeDecodeError:
        prints('pdfinfo returned no UTF-8 data')
        return None

    for line in info_raw.splitlines():
        if ':' not in line:
            continue
        field, val = line.partition(':')[::2]
        val = val.strip()
        if field and val:
            ans[field] = val.strip()

    # Now read XMP metadata
    # Versions of poppler before 0.47.0 used to print out both the Info dict and
    # XMP metadata packet together. However, since that changed in
    # https://cgit.freedesktop.org/poppler/poppler/commit/?id=c91483aceb1b640771f572cb3df9ad707e5cad0d
    # we can no longer rely on it.
    try:
        raw = check_output(pdfinfo, '-meta', 'src.pdf').strip()
    except subprocess.CalledProcessError as e:
        prints(f'pdfinfo failed to read XML metadata with return code: {e.returncode}')
    else:
        parts = re.split(rb'^Metadata:', raw, maxsplit=1, flags=re.MULTILINE)
        if len(parts) > 1:
            # old poppler < 0.47.0
            raw = parts[1].strip()
        if raw:
            ans['xmp_metadata'] = raw

    if get_cover:
        try:
            check_call(pdftoppm, '-singlefile', '-jpeg', '-cropbox', 'src.pdf', 'cover')
        except subprocess.CalledProcessError as e:
            prints(f'pdftoppm errored out with return code: {e.returncode}')

    return ans


def page_images(
    pdfpath: str,
    outputdir: str = '.',
    first: int = 1,
    last: int | None = 1,
    image_format: str = 'jpeg',
    prefix: str = 'page-images',
    scale_to: int = 0,
    singlefile: bool = False,
) -> None:
    """
    Render pages first to last of the PDF as images. If last is None, render
    all pages from first to the end. If scale_to is not zero, scale the images
    so that their longer side is scale_to pixels. As there is no safe way to
    pass non-ASCII paths to pdftoppm, use relative paths when the absolute
    paths could contain non-ASCII characters.

    The images are named prefix-N.ext where N is the page number, padded with
    zeros to the number of digits of the page count of the PDF. If singlefile
    is True, only the page first is rendered, to an image named prefix.ext
    regardless of the page count.
    """
    pdftoppm = get_tools()[1]
    page_range = ['-f', str(first)] + ([] if last is None else ['-l', str(last)])
    if singlefile:
        page_range.append('-singlefile')
    scale = ['-scale-to', str(scale_to)] if scale_to else []
    try:
        check_call(
            pdftoppm,
            '-cropbox',
            '-' + image_format,
            *page_range,
            *scale,
            pdfpath,
            os.path.join(outputdir, prefix),
        )
    except subprocess.CalledProcessError as e:
        raise ValueError(f'Failed to render PDF, pdftoppm errorcode: {e.returncode}')


# With fewer pages for each pdftoppm process, the start of the process costs more time than it saves
MIN_PAGES_PER_PROCESS = 4


def pdf_page_count(pdfpath: str) -> int:
    """Return the page count of the PDF from pdfinfo, or 0 if pdfinfo fails."""
    try:
        raw = check_output(get_tools()[0], pdfpath)
    except (OSError, subprocess.CalledProcessError) as e:
        prints(f'pdfinfo failed to read the page count of the PDF: {e}')
        return 0
    q = re.search(rb'^Pages:\s*(\d+)', raw, flags=re.MULTILINE)
    return int(q.group(1)) if q is not None else 0


def render_all_pages(pdfpath: str, outputdir: str = '.', prefix: str = 'page-images', scale_to: int = 0, max_workers: int = 0) -> None:
    """
    Render all pages of the PDF as JPEG images, as page_images() does with
    last=None, but with one pdftoppm process for each range of pages. The files
    are the same, as pdftoppm pads the page number to the digits of the page
    count of the PDF.
    """
    from concurrent.futures import ThreadPoolExecutor

    from calibre import detect_ncpus

    # pdfinfo and pdftoppm both use poppler, so they agree on the page count
    count = pdf_page_count(pdfpath)
    workers = min(max_workers or detect_ncpus(), count // MIN_PAGES_PER_PROCESS)
    if workers < 2:
        page_images(pdfpath, outputdir, last=None, prefix=prefix, scale_to=scale_to)
        return
    step = -(-count // workers)
    # The last range has no last page, so that no page is lost if the count is wrong
    ranges = [(first, first + step - 1 if first + step <= count else None) for first in range(1, count + 1, step)]
    try:
        with ThreadPoolExecutor(max_workers=len(ranges)) as pool:
            futures = [pool.submit(page_images, pdfpath, outputdir, first, last, 'jpeg', prefix, scale_to) for first, last in ranges]
            for future in futures:
                future.result()
    except (ValueError, OSError, RuntimeError) as e:
        # A failed range, or a process or thread that could not be started,
        # gets one pdftoppm for all pages, as before
        prints(f'Rendering the PDF pages in parallel failed, rendering them with one pdftoppm process: {e}')
        page_images(pdfpath, outputdir, last=None, prefix=prefix, scale_to=scale_to)


def is_pdf_encrypted(path_to_pdf: str) -> bool:
    pdfinfo = get_tools()[0]
    raw = check_output(pdfinfo, path_to_pdf)
    q = re.search(rb'^Encrypted:\s*(\S+)', raw, flags=re.MULTILINE)
    if q is not None:
        return q.group(1) == b'yes'
    return False


def get_metadata(stream: IO[bytes], cover: bool = True) -> Metadata:
    with TemporaryDirectory('_pdf_metadata_read') as pdfpath:
        stream.seek(0)
        with open(os.path.join(pdfpath, 'src.pdf'), 'wb') as f:
            shutil.copyfileobj(stream, f)
        try:
            res = fork_job('calibre.ebooks.metadata.pdf', 'read_info', (pdfpath, bool(cover)))
        except WorkerError as e:
            prints(e.orig_tb)
            raise RuntimeError('Failed to run pdfinfo')
        info = res['result']
        with open(res['stdout_stderr'], 'rb') as f:
            raw = f.read().strip()
            if raw:
                prints(raw)
        if info is None:
            raise ValueError('Could not read info dict from PDF')
        covpath = os.path.join(pdfpath, 'cover.jpg')
        cdata = None
        if cover and os.path.exists(covpath):
            with open(covpath, 'rb') as f:
                cdata = f.read()

    title = info.get('Title', None) or _('Unknown')
    au = info.get('Author', None)
    if au is None:
        au = [_('Unknown')]
    else:
        au = string_to_authors(au)
    mi = MetaInformation(title, au)
    # if isbn is not None:
    #     mi.isbn = isbn

    creator = info.get('Creator', None)
    if creator:
        mi.book_producer = creator

    keywords = info.get('Keywords', None)
    mi.tags = []
    if keywords:
        mi.tags = [x.strip() for x in keywords.split(',')]
        isbn = [check_isbn(x) for x in mi.tags if check_isbn(x)]
        if isbn:
            mi.isbn = isbn = isbn[0]
        mi.tags = [x for x in mi.tags if check_isbn(x) != isbn]

    subject = info.get('Subject', None)
    if subject:
        mi.tags.insert(0, subject)

    if 'xmp_metadata' in info:
        from calibre.ebooks.metadata.xmp import consolidate_metadata

        mi = consolidate_metadata(mi, info)

    # Look for recognizable identifiers in the info dict, if they were not
    # found in the XMP metadata
    for scheme, check_func in {'doi': check_doi, 'isbn': check_isbn}.items():
        if scheme not in mi.get_identifiers():
            for k, v in info.items():
                if k != 'xmp_metadata':
                    val = check_func(v)
                    if val:
                        mi.set_identifier(scheme, val)
                        break

    if cdata:
        mi.cover_data = ('jpeg', cdata)
    return mi


get_quick_metadata = partial(get_metadata, cover=False)

from calibre.utils.podofo import set_metadata as podofo_set_metadata


def set_metadata(stream: IO[bytes], mi: Metadata, null_fields: Collection[str] = ()) -> None:
    stream.seek(0)
    return podofo_set_metadata(stream, mi, null_fields=null_fields)
