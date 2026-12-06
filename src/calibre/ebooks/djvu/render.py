#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Olga Bulat

"""
Render the pages of DjVu files as images. The djvudec extension decodes the
image layers of a page and combines them; this module finds the layers: the
chunks of the page, of the files it includes, and the directory of a
multipage document (DjVu v3 spec, LizardTech, November 2005).
"""

import os
import shutil
import struct
from typing import IO, TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from qt.core import QImage

MAGIC = b'AT&T'
# FORM chunks nest a page in a document and nothing deeper, so a file nesting
# them further is corrupt, and would otherwise exhaust the stack
MAX_FORM_DEPTH = 4
# The component types of the directory of a multipage document (spec 8.3.2)
PAGE_COMPONENT = 1
# Image layers coded in ways that the djvudec extension does not decode
UNSUPPORTED_LAYERS = frozenset((b'BGjp', b'FGjp', b'BG2k', b'FG2k', b'Smmr'))
# The gamma pages are corrected to, as DjVuLibre does by default
DISPLAY_GAMMA = 2.2
# Rotations of the INFO chunk's flags, in degrees clockwise
ROTATIONS = {6: 270, 2: 180, 5: 90}
# The largest BZZ data of a directory or a palette, as decoded
MAX_BZZ_SIZE = 1 << 24
# The resolution pages are rendered at, unless a size is asked for, that of
# pdftoppm, which renders the pages of PDF files
RENDER_DPI = 150


class Chunk(NamedTuple):
    id: bytes
    # The type of a FORM chunk, such as DJVU, empty for any other chunk
    form: bytes
    data: memoryview
    children: tuple[Chunk, ...]


class Page(NamedTuple):
    # The size of the stored image, before its rotation
    width: int
    height: int
    dpi: int
    gamma: float
    rotation: int
    chunks: tuple[Chunk, ...]

    def chunk(self, id: bytes) -> Chunk | None:
        for c in self.chunks:
            if c.id == id:
                return c
        return None

    def all_chunks(self, id: bytes) -> list[memoryview]:
        return [c.data for c in self.chunks if c.id == id]


def parse_chunk(data: memoryview, off: int, depth: int = 0) -> tuple[Chunk, int]:
    """
    The IFF85 chunk starting at off in data (spec 8.2.1) and the offset just
    past it.
    """
    if off + 8 > len(data):
        raise ValueError(f'Truncated DjVu chunk at {off}')
    cid = bytes(data[off : off + 4])
    (size,) = struct.unpack_from('>I', data, off + 4)
    start, end = off + 8, off + 8 + size
    if end > len(data):
        raise ValueError(f'The DjVu chunk {cid!r} at {off} is {size} bytes, past the end of the file')
    if cid != b'FORM':
        return Chunk(cid, b'', data[start:end], ()), end
    if size < 4:
        raise ValueError(f'Truncated DjVu FORM chunk at {off}')
    if depth >= MAX_FORM_DEPTH:
        raise ValueError('DjVu FORM chunks nested too deeply')
    children = []
    pos = start + 4
    while pos < end:
        # Chunks start on even offsets
        if pos % 2:
            pos += 1
            if pos >= end:
                break
        child, pos = parse_chunk(data, pos, depth + 1)
        children.append(child)
    return Chunk(cid, bytes(data[start : start + 4]), data[start + 4 : end], tuple(children)), end


def bzz_decode(data: bytes | memoryview) -> bytes:
    from calibre_extensions import bzzdec

    return bzzdec.decode(data, MAX_BZZ_SIZE)


def parse_info(data: memoryview) -> tuple[int, int, int, float, int]:
    """
    The size, resolution, gamma and rotation of a page, from its INFO chunk
    (spec 8.3.11).
    """
    if len(data) < 5:
        raise ValueError(f'DjVu INFO chunk of {len(data)} bytes')
    width, height = struct.unpack_from('>HH', data)
    dpi, gamma, rotation = 300, DISPLAY_GAMMA, 0
    if len(data) >= 8:
        # Unlike the sizes, the resolution is least significant byte first
        dpi = struct.unpack_from('<H', data, 6)[0] or dpi
    if len(data) >= 9 and data[8]:
        gamma = data[8] / 10
    if len(data) >= 10:
        rotation = ROTATIONS.get(data[9] & 7, 0)
    if not width or not height:
        raise ValueError(f'DjVu page of {width}x{height} pixels')
    return width, height, dpi, gamma, rotation


class Document:
    """
    A DjVu document: a single page or a bundled multipage document. An
    indirect document, its pages in separate files, is not supported.
    """

    def __init__(self, data: bytes) -> None:
        if data[:4] != MAGIC:
            raise ValueError('Not a DjVu file')
        root, _ = parse_chunk(memoryview(data), 4)
        if root.id != b'FORM':
            raise ValueError(f'The DjVu file starts with {root.id!r}, not FORM')
        # The FORM chunks of the components of a multipage document by their
        # IDs, which INCL chunks name
        self.components: dict[str, Chunk] = {}
        self.pages: list[Chunk] = []
        if root.form == b'DJVU':
            self.pages.append(root)
        elif root.form == b'DJVM':
            self.parse_directory(root, memoryview(data))
        else:
            raise ValueError(f'Unknown DjVu document type {root.form!r}')

    def parse_directory(self, root: Chunk, data: memoryview) -> None:
        dirm = next((c for c in root.children if c.id == b'DIRM'), None)
        if dirm is None:
            raise ValueError('Multipage DjVu document without a DIRM chunk')
        raw = dirm.data
        if len(raw) < 3:
            raise ValueError('Truncated DjVu DIRM chunk')
        if not raw[0] & 0x80:
            raise ValueError('Indirect DjVu documents, their pages in separate files, are not supported')
        (n,) = struct.unpack_from('>H', raw, 1)
        if len(raw) < 3 + 4 * n:
            raise ValueError('Truncated DjVu DIRM offsets')
        offsets = struct.unpack_from(f'>{n}I', raw, 3)
        directory = bzz_decode(raw[3 + 4 * n :])
        # Sizes (3 bytes each), flags (1 byte each), then the strings
        if len(directory) < 4 * n:
            raise ValueError('Truncated DjVu DIRM directory')
        flags = directory[3 * n : 4 * n]
        strings = iter(directory[4 * n :].split(b'\0'))
        for i in range(n):
            cid = next(strings, b'').decode('utf-8', 'replace')
            # The name and the title of the component, when they differ
            # from its ID
            if flags[i] & 0x80:
                next(strings, None)
            if flags[i] & 0x40:
                next(strings, None)
            form, _ = parse_chunk(data, offsets[i], 1)
            if form.id != b'FORM':
                raise ValueError(f'The DjVu component {cid!r} is a {form.id!r} chunk')
            self.components[cid] = form
            if flags[i] & 0x3F == PAGE_COMPONENT:
                self.pages.append(form)

    @property
    def page_count(self) -> int:
        return len(self.pages)

    def collect(self, form: Chunk, chunks: list[Chunk], seen: set[str]) -> None:
        # The chunks of form, those of the files it includes in their place
        # (spec 8.3.12)
        for c in form.children:
            if c.id != b'INCL':
                chunks.append(c)
                continue
            cid = bytes(c.data).rstrip(b'\0\n ').decode('utf-8', 'replace')
            if cid in seen:
                continue
            seen.add(cid)
            included = self.components.get(cid)
            if included is None:
                raise ValueError(f'The DjVu file {cid!r} that a page includes is not in the document')
            self.collect(included, chunks, seen)

    def page(self, i: int) -> Page:
        """Page i, counted from 0"""
        if not 0 <= i < len(self.pages):
            raise IndexError(f'DjVu page {i + 1} of {len(self.pages)}')
        form = self.pages[i]
        if form.form != b'DJVU':
            raise ValueError(f'DjVu page {i + 1} is a FORM:{form.form!r}')
        chunks: list[Chunk] = []
        self.collect(form, chunks, set())
        info = next((c for c in chunks if c.id == b'INFO'), None)
        if info is None:
            raise ValueError(f'DjVu page {i + 1} has no INFO chunk')
        return Page(*parse_info(info.data), tuple(chunks))


def gamma_table(gamma: float) -> bytes | None:
    """
    Maps each sample v to 255*(v/255)^(gamma/2.2), for a page made for a
    device of that gamma; None when no correction is needed. DjVuLibre takes
    gammas outside [0.3, 5] as the nearer bound.
    """
    gamma = max(0.3, min(gamma, 5))
    if abs(gamma - DISPLAY_GAMMA) < 1e-9:
        return None
    return bytes(int(255 * (v / 255) ** (gamma / DISPLAY_GAMMA) + 0.5) for v in range(256))


def decode_palette(data: memoryview, lut: bytes | None) -> tuple[bytes, bytes | None]:
    """
    The colors of an FGbz chunk (spec 8.3.10) as RGB triples, gamma
    corrected, and the color of each blit as 16-bit big endian integers,
    None when the chunk has none. The blit count is a plain 24-bit integer
    after the colors, and only the indices that follow are BZZ coded.
    """
    if len(data) < 3:
        raise ValueError('DjVu FGbz chunk too short')
    version = data[0]
    if version & 0x7F:
        raise ValueError(f'DjVu FGbz version {version & 0x7F}')
    (n,) = struct.unpack_from('>H', data, 1)
    if len(data) < 3 + 3 * n:
        raise ValueError(f'DjVu FGbz chunk too short for {n} colors')
    bgr = bytes(data[3 : 3 + 3 * n])
    colors = bytearray(3 * n)
    colors[0::3], colors[1::3], colors[2::3] = bgr[2::3], bgr[1::3], bgr[0::3]
    if lut is not None:
        colors = bytearray(colors.translate(lut))
    rest = data[3 + 3 * n :]
    if not version & 0x80:
        return bytes(colors), None
    if len(rest) < 3:
        raise ValueError('DjVu FGbz chunk without its blit count')
    count = rest[0] << 16 | rest[1] << 8 | rest[2]
    raw = bzz_decode(rest[3:])
    if len(raw) < 2 * count:
        raise ValueError(f'DjVu FGbz chunk has {len(raw) // 2} of {count} color indices')
    index = raw[: 2 * count]
    if count and max(struct.unpack(f'>{count}H', index)) >= n:
        raise ValueError(f'DjVu FGbz color index past its {n} colors')
    return bytes(colors), index


def render_rgb(page: Page) -> bytes:
    """
    The page at full size, before its rotation, as RGB rows top first.
    """
    from calibre_extensions import djvudec

    if unsupported := sorted(c.id.decode('ascii', 'replace') for c in page.chunks if c.id in UNSUPPORTED_LAYERS):
        raise ValueError(f'DjVu layers of type {", ".join(unsupported)} are not supported')
    sjbz, djbz, fgbz = page.chunk(b'Sjbz'), page.chunk(b'Djbz'), page.chunk(b'FGbz')
    bg44 = page.all_chunks(b'BG44')
    lut = gamma_table(page.gamma)
    colors = index = None
    # A page without a background is bitonal, whatever its colors, and so
    # is one with a background but no colors for its mask
    if sjbz is not None and fgbz is not None and bg44:
        colors, index = decode_palette(fgbz.data, lut)
    return djvudec.render_page(
        page.width,
        page.height,
        lut,
        None if sjbz is None else sjbz.data,
        None if djbz is None else djbz.data,
        bg44,
        page.all_chunks(b'FG44'),
        colors,
        index,
    )


def render_page(doc: Document, i: int, scale_to: int = 0, dpi: int = RENDER_DPI) -> QImage:
    """
    Page i of doc, counted from 0, turned as it should be shown. It is scaled
    down to dpi, from the resolution in its INFO chunk, or, if scale_to is
    not zero, so that its longer side is scale_to pixels.
    """
    from qt.core import QImage, Qt, QTransform

    page = doc.page(i)
    rgb = render_rgb(page)
    # The image shares the memory of rgb, so is scaled or copied before rgb
    # goes, and scaled before it is turned, which takes far less time once
    # it is smaller. Its longer side, which scaling sets, is the same turned.
    img = QImage(rgb, page.width, page.height, 3 * page.width, QImage.Format.Format_RGB888)
    longer = max(page.width, page.height)
    size = scale_to or (longer * dpi // page.dpi if dpi < page.dpi else longer)
    if size < longer:
        img = img.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    else:
        img = img.copy()
    del rgb
    if page.rotation:
        img = img.transformed(QTransform().rotate(page.rotation))
    return img


def page_images(path: str, outputdir: str = '.', first: int = 1, last: int | None = 1, prefix: str = 'page-images', scale_to: int = 0) -> None:
    """
    Render pages first to last of the DjVu file, counted from 1, as JPEG
    images, as calibre.ebooks.metadata.pdf.page_images() does for PDF: at
    RENDER_DPI, or, if scale_to is not zero, so that their longer side is
    scale_to pixels. If last is None, render all pages from first to the end.
    The images are named prefix-N.jpg where N is the page number, padded with
    zeros to the number of digits of the page count. A page that cannot be
    rendered, such as one with JPEG layers, is left out, unless no page can be.
    """
    from calibre import prints
    from calibre.utils.img import save_image

    with open(path, 'rb') as f:
        doc = Document(f.read())
    end = doc.page_count if last is None else min(last, doc.page_count)
    digits = len(str(doc.page_count))
    error: Exception | None = None
    rendered = 0
    for n in range(first, end + 1):
        try:
            img = render_page(doc, n - 1, scale_to)
        except (ValueError, MemoryError) as e:
            prints(f'Could not render page {n} of the DjVu file: {e}')
            error = error or e
            continue
        save_image(img, os.path.join(outputdir, f'{prefix}-{n:0{digits}d}.jpg'))
        rendered += 1
    if error is not None and not rendered:
        raise error


def cover_image(data: bytes) -> bytes:
    """The first page of a DjVu file as a JPEG image, at RENDER_DPI"""
    from calibre.utils.img import image_to_data

    return image_to_data(render_page(Document(data), 0), fmt='JPEG')


def cover_image_from_path(path: str) -> bytes:
    """cover_image() of the DjVu file at path"""
    with open(path, 'rb') as f:
        return cover_image(f.read())


# The time a worker process may take to render, in seconds
WORKER_TIMEOUT = 120


def in_worker(func_name: str, *args: object, **kwargs: object) -> object:
    """
    Call func_name of this module in a worker process, so that a corrupt or
    malicious file that makes the decoder crash or use a lot of memory
    affects only the worker. Raises ValueError with the worker's error.
    """
    from calibre.utils.ipc.simple_worker import WorkerError, fork_job

    try:
        res = fork_job(__name__, func_name, args, kwargs, timeout=WORKER_TIMEOUT, no_output=True)
    except WorkerError as e:
        lines = e.orig_tb.strip().splitlines()
        raise ValueError(f'Failed to render the DjVu file: {lines[-1] if lines else e}') from e
    return res['result']


def page_images_in_worker(path: str, outputdir: str = '.', first: int = 1, last: int | None = 1, scale_to: int = 0) -> None:
    """page_images() in a worker process"""
    in_worker('page_images', path, outputdir, first=first, last=last, scale_to=scale_to)


def cover_image_in_worker(stream: IO[bytes]) -> bytes:
    """cover_image() of the DjVu file in stream, in a worker process"""
    from calibre.ptempfile import TemporaryDirectory

    with TemporaryDirectory('_djvu_cover') as tdir:
        path = os.path.join(tdir, 'src.djvu')
        stream.seek(0)
        with open(path, 'wb') as f:
            shutil.copyfileobj(stream, f)
        data = in_worker('cover_image_from_path', path)
    if not isinstance(data, bytes):
        raise TypeError(f'The worker rendered the DjVu cover as {type(data).__name__}, not bytes')
    return data
