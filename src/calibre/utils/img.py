#!/usr/bin/env python
# License: GPLv3 Copyright: 2015-2019, Kovid Goyal <kovid at kovidgoyal.net>

import errno
import os
import shutil
import subprocess
import sys
import tempfile
from io import BytesIO
from threading import Thread
from typing import IO, TYPE_CHECKING, Self, TypedDict, Unpack, overload

from calibre import fit_image, force_unicode
from calibre.constants import cli_only, iswindows
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.config_base import tweaks
from calibre.utils.filenames import atomic_rename
from calibre.utils.imghdr import what
from calibre.utils.resources import get_image_path as I

if not cli_only:
    from qt.core import QBuffer, QByteArray, QColor, QImage, QImageReader, QImageWriter, QIODevice, QPixmap, Qt, QTransform, qRgba

    from calibre_extensions import avif as _avif_plugin  # ruff: ignore[unused-import]  registers the AVIF image format with Qt
    from calibre_extensions import imageops
    from calibre_extensions import jxl as _jxl_plugin  # ruff: ignore[unused-import]  registers the JPEG-XL image format with Qt

if TYPE_CHECKING:
    from collections.abc import Sequence

    from lxml.etree import _Element
    from PIL.Image import Image as PILImage

    from calibre.utils.speedups import ReadOnlyFileBuffer

    class ImageToDataKwargs(TypedDict, total=False):
        compression_quality: int
        fmt: str
        png_compression_level: int
        jpeg_optimized: bool
        jpeg_progressive: bool


# Utilities {{{
class NotImage(ValueError):
    pass


def normalize_format_name(fmt: str) -> str:
    fmt = fmt.lower()
    if fmt == 'jpg':
        fmt = 'jpeg'
    return fmt


def get_exe_path(name: str) -> str:
    from calibre.ebooks.pdf.pdftohtml import PDFTOHTML

    base = os.path.dirname(PDFTOHTML)
    if iswindows:
        name += '-calibre.exe'
    if not base:
        return name
    return os.path.join(base, name)


def load_jxr_data(data: bytes) -> QImage:
    with TemporaryDirectory() as tdir:
        if isinstance(tdir, bytes):
            tdir = os.fsdecode(tdir)
        with open(os.path.join(tdir, 'input.jxr'), 'wb') as f:
            f.write(data)
        cmd = [get_exe_path('JxrDecApp'), '-i', 'input.jxr', '-o', 'output.tif']
        creationflags = subprocess.DETACHED_PROCESS if iswindows else 0
        subprocess.Popen(cmd, cwd=tdir, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, creationflags=creationflags).wait()
        i = QImage()
        if not i.load(os.path.join(tdir, 'output.tif')):
            raise NotImage('Failed to convert JPEG-XR image')
        return i


# }}}

# png <-> gif {{{


def png_data_to_gif_data(data: bytes) -> bytes:
    from PIL import Image

    img = Image.open(BytesIO(data))
    buf = BytesIO()
    if img.mode in ('p', 'P'):
        transparency = img.info.get('transparency')
        if transparency is not None:
            img.save(buf, 'gif', transparency=transparency)
        else:
            img.save(buf, 'gif')
    elif img.mode in ('rgba', 'RGBA'):
        alpha = img.split()[3]
        mask = Image.eval(alpha, lambda a: 255 if a <= 128 else 0)
        img = img.convert('RGB').convert('P', palette=Image.ADAPTIVE, colors=255)  # type: ignore
        img.paste(255, mask)
        img.save(buf, 'gif', transparency=255)
    else:
        img = img.convert('P', palette=Image.ADAPTIVE)  # type: ignore
        img.save(buf, 'gif')
    return buf.getvalue()


class AnimatedGIF(ValueError):
    pass


def gif_data_to_png_data(data: bytes, discard_animation: bool = False) -> bytes:
    from PIL import Image

    img = Image.open(BytesIO(data))
    try:
        is_animated = img.is_animated  # type: ignore
    except Exception:
        is_animated = False
    if is_animated and not discard_animation:
        raise AnimatedGIF()
    buf = BytesIO()
    img.save(buf, 'png')
    return buf.getvalue()


# }}}

# Loading images {{{


def set_image_allocation_limit(size_in_mb: int = 1024) -> None:
    from calibre_extensions.progress_indicator import set_image_allocation_limit as impl

    impl(size_in_mb)


def null_image() -> QImage:
    "Create an invalid image. For internal use."
    return QImage()


def image_from_data(data: QImage | bytes) -> QImage:
    "Create an image object from data, which should be a bytestring."
    if isinstance(data, QImage):
        return data
    set_image_allocation_limit()
    i = QImage()
    if not imageops.load_from_data_without_gil(i, data):
        q = what(None, data)
        if q == 'jxr':
            return load_jxr_data(data)
        ba = QByteArray(data)
        buf = QBuffer(ba)
        buf.open(QIODevice.OpenModeFlag.ReadOnly)
        r = QImageReader(buf)
        i = r.read()
        buf.close()
        if i.isNull():
            raise NotImage(f'Not a valid image (detected type: {q}). Error: {r.errorString()}')
    return i


def image_from_path(path: str) -> QImage:
    "Load an image from the specified path."
    with open(path, 'rb') as f:
        return image_from_data(f.read())


def image_from_x(x: str | bytes | bytearray | QImage | QPixmap | IO[bytes]) -> QImage:
    "Create an image from a bytestring or a path or a file like object."
    if isinstance(x, str):
        return image_from_path(x)
    if hasattr(x, 'read'):
        return image_from_data(x.read())  # ty: ignore[not-callable]
    if isinstance(x, (bytes, QImage)):
        return image_from_data(x)
    if isinstance(x, bytearray):
        return image_from_data(bytes(x))
    if isinstance(x, QPixmap):
        return x.toImage()
    raise TypeError(f'Unknown image src type: {type(x)}')


def image_and_format_from_data(data: bytes) -> tuple[QImage, str]:
    "Create an image object from the specified data which should be a bytestring and also return the format of the image"
    ba = QByteArray(data)
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.ReadOnly)
    r = QImageReader(buf)
    fmt = bytes(r.format()).decode('utf-8')
    ans = r.read()
    buf.close()
    del r
    return ans, fmt


# }}}

# Saving images {{{


def image_to_data(
    img: QImage,
    compression_quality: int = 95,
    fmt: str = 'JPEG',
    png_compression_level: int = 9,
    jpeg_optimized: bool = True,
    jpeg_progressive: bool = False,
) -> bytes:
    """
    Serialize image to bytestring in the specified format.

    :param compression_quality: is for JPEG, WEBP and JXL and goes from 0 to 100.
                                100 being lowest compression, highest image quality. For WEBP 100 means lossless with effort of 70.
                                For JXL 100 means lossless.
    :param png_compression_level: is for PNG and goes from 0-9. 9 being highest compression.
    :param jpeg_optimized: Turns on the 'optimize' option for libjpeg which losslessly reduce file size
    :param jpeg_progressive: Turns on the 'progressive scan' option for libjpeg which allows JPEG images to be downloaded in streaming fashion
    """
    fmt = fmt.upper()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if fmt == 'GIF':
        w = QImageWriter(buf, b'PNG')
        w.setQuality(90)
        if not w.write(img):
            raise ValueError('Failed to export image as ' + fmt + ' with error: ' + w.errorString())
        return png_data_to_gif_data(ba.data())
    is_jpeg = fmt in ('JPG', 'JPEG')
    w = QImageWriter(buf, fmt.encode('ascii'))
    if is_jpeg:
        if img.hasAlphaChannel():
            img = blend_image(img)
        # QImageWriter only gained the following options in Qt 5.5
        if jpeg_optimized:
            w.setOptimizedWrite(True)
        if jpeg_progressive:
            w.setProgressiveScanWrite(True)
        w.setQuality(compression_quality)
    elif fmt == 'PNG':
        cl = min(9, max(0, png_compression_level))
        w.setQuality(10 * (9 - cl))
    elif fmt in ('WEBP', 'JXL'):
        w.setQuality(compression_quality)
    if not w.write(img):
        raise ValueError('Failed to export image as ' + fmt + ' with error: ' + w.errorString())
    return ba.data()


def save_image(img: QImage | bytes, path: str, **kw: Unpack[ImageToDataKwargs]) -> None:
    """Save image to the specified path. Image format is taken from the file
    extension. You can pass the same keyword arguments as for the
    `image_to_data()` function."""
    fmt = path.rpartition('.')[-1]
    kw['fmt'] = kw.get('fmt', fmt)
    with open(path, 'wb') as f:
        f.write(image_to_data(image_from_data(img), **kw))


@overload
def save_cover_data_to(
    data: QImage | bytes,
    path: None = None,
    bgcolor: str = '#ffffff',
    resize_to: tuple[float, float] | None = None,
    compression_quality: int = 90,
    minify_to: tuple[float, float] | None = None,
    grayscale: bool = False,
    eink: bool = False,
    letterbox: bool = False,
    letterbox_color: str = '#000000',
    data_fmt: str = 'jpeg',
) -> bytes: ...
@overload
def save_cover_data_to(
    data: QImage | bytes,
    path: str,
    bgcolor: str = '#ffffff',
    resize_to: tuple[float, float] | None = None,
    compression_quality: int = 90,
    minify_to: tuple[float, float] | None = None,
    grayscale: bool = False,
    eink: bool = False,
    letterbox: bool = False,
    letterbox_color: str = '#000000',
    data_fmt: str = 'jpeg',
) -> None: ...
def save_cover_data_to(
    data: QImage | bytes,
    path: str | None = None,
    bgcolor: str = '#ffffff',
    resize_to: tuple[float, float] | None = None,
    compression_quality: int = 90,
    minify_to: tuple[float, float] | None = None,
    grayscale: bool = False,
    eink: bool = False,
    letterbox: bool = False,
    letterbox_color: str = '#000000',
    data_fmt: str = 'jpeg',
) -> bytes | QImage | None:
    """
    Saves image in data to path, in the format specified by the path
    extension. Removes any transparency. If there is no transparency and no
    resize and the input and output image formats are the same, no changes are
    made.

    :param data: Image data as bytestring
    :param path: If None img data is returned, in JPEG format
    :param data_fmt: The fmt to return data in when path is None. Defaults to JPEG
    :param compression_quality: The quality of the image after compression.
        Number between 1 and 100. 1 means highest compression, 100 means no
        compression (lossless). When generating PNG this number is divided by 10
        for the png_compression_level.
    :param bgcolor: The color for transparent pixels. Must be specified in hex.
    :param resize_to: A tuple (width, height) or None for no resizing
    :param minify_to: A tuple (width, height) to specify maximum target size.
        The image will be resized to fit into this target size. If None the
        value from the tweak is used.
    :param grayscale: If True, the image is converted to grayscale,
        if that's not already the case.
    :param eink: If True, the image is dithered down to the 16 specific shades
        of gray of the eInk palette.
        Works best with formats that actually support color indexing (i.e., PNG)
    :param letterbox: If True, in addition to fit resize_to inside minify_to,
        the image will be letterboxed (i.e., centered on a black background).
    :param letterbox_color: If letterboxing is used, this is the background color
        used. The default is black.
    """
    fmt = normalize_format_name(data_fmt if path is None else os.path.splitext(path)[1][1:])
    if isinstance(data, QImage):
        img = data
        changed = True
    else:
        img, orig_fmt = image_and_format_from_data(data)
        orig_fmt = normalize_format_name(orig_fmt)
        changed = fmt != orig_fmt
    if resize_to is not None:
        changed = True
        img = img.scaled(
            int(resize_to[0]),
            int(resize_to[1]),
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    owidth, oheight = img.width(), img.height()
    if minify_to is None:
        nwidth, nheight = tweaks['maximum_cover_size']
        nwidth, nheight = max(1, nwidth), max(1, nheight)
    else:
        nwidth, nheight = minify_to

    if letterbox:
        img = blend_on_canvas(img, nwidth, nheight, bgcolor=letterbox_color)
        # Check if we were minified
        if oheight != nheight or owidth != nwidth:
            changed = True
    else:
        scaled, nwidth, nheight = fit_image(owidth, oheight, nwidth, nheight)
        if scaled:
            changed = True
            img = img.scaled(
                int(nwidth),
                int(nheight),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
    if img.hasAlphaChannel():
        changed = True
        img = blend_image(img, bgcolor)
    if grayscale and not eink:
        if not img.allGray():
            changed = True
            img = grayscale_image(img)
    if eink:
        # NOTE: Keep in mind that JPG does NOT actually support indexed colors, so the JPG algorithm will then smush everything back into a 256c mess...
        #       Thankfully, Nickel handles PNG just fine, and we potentially generate smaller files to boot, because they can be properly color indexed ;).
        img = eink_dither_image(img)
        changed = True
    if path is None:
        return image_to_data(img, compression_quality, fmt, compression_quality // 10) if changed else data
    with open(path, 'wb') as f:
        f.write(image_to_data(img, compression_quality, fmt, compression_quality // 10) if changed else data)  # ty: ignore[invalid-argument-type]


# }}}

# Overlaying images {{{


def blend_on_canvas(img: QImage, width: float, height: float, bgcolor: str = '#ffffff') -> QImage:
    "Blend the `img` onto a canvas with the specified background color and size"
    w, h = img.width(), img.height()
    scaled, nw, nh = fit_image(w, h, width, height)
    if scaled:
        img = img.scaled(int(nw), int(nh), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
        w, h = nw, nh
    canvas = QImage(int(width), int(height), QImage.Format.Format_RGB32)
    canvas.fill(QColor(bgcolor))
    overlay_image(img, canvas, (width - w) // 2, (height - h) // 2)
    return canvas


class Canvas:
    def __init__(self, width: float, height: float, bgcolor: str = '#ffffff') -> None:
        self.img = QImage(int(width), int(height), QImage.Format.Format_RGB32)
        self.img.fill(QColor(bgcolor))

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def compose(self, img: QImage | bytes, x: float = 0, y: float = 0) -> None:
        img = image_from_data(img)
        overlay_image(img, self.img, x, y)

    def export(self, fmt: str = 'JPEG', compression_quality: int = 95) -> bytes:
        return image_to_data(self.img, compression_quality=compression_quality, fmt=fmt)


def create_canvas(width: float, height: float, bgcolor: str = '#ffffff') -> QImage:
    "Create a blank canvas of the specified size and color"
    img = QImage(int(width), int(height), QImage.Format.Format_RGB32)
    img.fill(QColor(bgcolor))
    return img


def overlay_image(img: QImage, canvas: QImage | None = None, left: float = 0, top: float = 0) -> QImage:
    "Overlay the `img` onto the canvas at the specified position"
    if canvas is None:
        canvas = QImage(img.size(), QImage.Format.Format_RGB32)
        canvas.fill(Qt.GlobalColor.white)
    left, top = int(left), int(top)
    imageops.overlay(img, canvas, left, top)
    return canvas


def texture_image(canvas: QImage, texture: QImage) -> QImage:
    "Repeatedly tile the image `texture` across and down the image `canvas`"
    if canvas.hasAlphaChannel():
        canvas = blend_image(canvas)
    return imageops.texture_image(canvas, texture)


def blend_image(img: QImage, bgcolor: str = '#ffffff') -> QImage:
    "Used to convert images that have semi-transparent pixels to opaque by blending with the specified color"
    canvas = QImage(img.size(), QImage.Format.Format_RGB32)
    canvas.fill(QColor(bgcolor))
    overlay_image(img, canvas)
    return canvas


# }}}

# Image borders {{{


def add_borders_to_image(img: QImage | bytes, left: int = 0, top: int = 0, right: int = 0, bottom: int = 0, border_color: str = '#ffffff') -> QImage:
    img = image_from_data(img)
    if not (left > 0 or right > 0 or top > 0 or bottom > 0):
        return img
    canvas = QImage(int(img.width() + left + right), int(img.height() + top + bottom), QImage.Format.Format_RGB32)
    canvas.fill(QColor(border_color))
    overlay_image(img, canvas, left, top)
    return canvas


def remove_borders_from_image(img: QImage | bytes, fuzz: float | None = None) -> QImage:
    """Try to auto-detect and remove any borders from the image. Returns
    the image itself if no borders could be removed. `fuzz` is a measure of
    what colors are considered identical (must be a number between 0 and 255 in
    absolute intensity units). Default is from a tweak whose default value is 10."""
    fuzz = tweaks['cover_trim_fuzz_value'] if fuzz is None else fuzz
    img = image_from_data(img)
    ans = imageops.remove_borders(img, int(max(0, fuzz)))
    return ans if ans.size() != img.size() else img


# }}}

# Cropping/scaling of images {{{


def resize_image(img: QImage, width: float, height: float) -> QImage:
    return img.scaled(int(width), int(height), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)


def resize_to_fit(img: QImage | bytes, width: float, height: float) -> tuple[bool, QImage]:
    img = image_from_data(img)
    resize_needed, nw, nh = fit_image(img.width(), img.height(), width, height)
    if resize_needed:
        img = resize_image(img, nw, nh)
    return resize_needed, img


def clone_image(img: QImage) -> QImage:
    """Returns a shallow copy of the image. However, the underlying data buffer
    will be automatically copied-on-write"""
    return QImage(img)


def scale_image(
    data: QImage | bytes, width: float = 60, height: float = 80, compression_quality: int = 70, as_png: bool = False, preserve_aspect_ratio: bool = True
) -> tuple[int, int, bytes]:
    """Scale an image, returning it as either JPEG or PNG data (bytestring).
    Transparency is alpha blended with white when converting to JPEG. Is thread
    safe and does not require a QApplication."""
    # We use Qt instead of ImageMagick here because ImageMagick seems to use
    # some kind of memory pool, causing memory consumption to sky rocket.
    img = image_from_data(data)
    if preserve_aspect_ratio:
        scaled, nwidth, nheight = fit_image(img.width(), img.height(), width, height)
        if scaled:
            img = img.scaled(
                int(nwidth),
                int(nheight),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
    elif img.width() != width or img.height() != height:
        img = img.scaled(int(width), int(height), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    fmt = 'PNG' if as_png else 'JPEG'
    w, h = img.width(), img.height()
    return w, h, image_to_data(img, compression_quality=compression_quality, fmt=fmt)


def crop_image(img: QImage | bytes, x: float, y: float, width: float, height: float) -> QImage:
    """
    Return the specified section of the image.

    :param x, y: The top left corner of the crop box
    :param width, height: The width and height of the crop box. Note that if
    the crop box exceeds the source images dimensions, width and height will be
    auto-truncated.
    """
    img = image_from_data(img)
    width = min(width, img.width() - x)
    height = min(height, img.height() - y)
    return img.copy(int(x), int(y), int(width), int(height))


# }}}

# Image transformations {{{


def grayscale_image(img: QImage | bytes) -> QImage:
    return imageops.grayscale(image_from_data(img))


def set_image_opacity(img: QImage | bytes, alpha: float = 0.5) -> QImage:
    """Change the opacity of `img`. Note that the alpha value is multiplied to
    any existing alpha values, so you cannot use this function to convert a
    semi-transparent image to an opaque one. For that use `blend_image()`."""
    return imageops.set_opacity(image_from_data(img), alpha)


def flip_image(img: QImage | bytes, horizontal: bool = False, vertical: bool = False) -> QImage:
    return image_from_data(img).mirrored(horizontal, vertical)


def image_has_transparent_pixels(img: QImage | bytes) -> bool:
    "Return True iff the image has at least one semi-transparent pixel"
    img = image_from_data(img)
    if img.isNull():
        return False
    return imageops.has_transparent_pixels(img)


def rotate_image(img: QImage | bytes, degrees: float) -> QImage:
    t = QTransform()
    t.rotate(degrees)
    return image_from_data(img).transformed(t)


def gaussian_sharpen_image(img: QImage | bytes, radius: float = 0, sigma: float = 3, high_quality: bool = True) -> QImage:
    return imageops.gaussian_sharpen(image_from_data(img), max(0, radius), sigma, high_quality)


def gaussian_blur_image(img: QImage | bytes, radius: float = -1, sigma: float = 3) -> QImage:
    return imageops.gaussian_blur(image_from_data(img), max(0, radius), sigma)


def despeckle_image(img: QImage | bytes) -> QImage:
    return imageops.despeckle(image_from_data(img))


def oil_paint_image(img: QImage | bytes, radius: float = -1, high_quality: bool = True) -> QImage:
    return imageops.oil_paint(image_from_data(img), radius, high_quality)


def normalize_image(img: QImage | bytes) -> QImage:
    return imageops.normalize(image_from_data(img))


def quantize_image(img: QImage | bytes, max_colors: int = 256, dither: bool = True, palette: str | Sequence[str] = '') -> QImage:
    """Quantize the image to contain a maximum of `max_colors` colors. By
    default a palette is chosen automatically, if you want to use a fixed
    palette, then pass in a list of color names in the `palette` variable. If
    you, specify a palette `max_colors` is ignored. Note that it is possible
    for the actual number of colors used to be less than max_colors.

    :param max_colors: Max. number of colors in the auto-generated palette. Must be between 2 and 256.
    :param dither: Whether to use dithering or not. dithering is almost always a good thing.
    :param palette: Use a manually specified palette instead. For example: palette='red green blue #eee'
    """
    img = image_from_data(img)
    if img.hasAlphaChannel():
        img = blend_image(img)
    colors = palette.split() if palette and isinstance(palette, (str, bytes)) else palette
    return imageops.quantize(img, int(max_colors), dither, tuple(QColor(x).rgb() for x in colors))


def eink_dither_image(img: QImage | bytes) -> QImage:
    """Dither the source image down to the eInk palette of 16 shades of grey,
    using ImageMagick's OrderedDither algorithm.

    NOTE: No need to call grayscale_image first, as this will inline a grayscaling pass if need be.

    Returns a QImage in Grayscale8 pixel format.
    """
    img = image_from_data(img)
    if img.hasAlphaChannel():
        img = blend_image(img)
    return imageops.ordered_dither(img)


# }}}

# Optimization of images {{{


def run_optimizer(file_path: str, cmd: list[str | bool], as_filter: bool = False, input_data: ReadOnlyFileBuffer | None = None) -> str | None:
    file_path = os.path.abspath(file_path)
    cwd = os.path.dirname(file_path)
    ext = os.path.splitext(file_path)[1]
    if not ext or len(ext) > 10 or not ext.startswith('.'):
        ext = '.jpg'
    fd, outfile = tempfile.mkstemp(dir=cwd, suffix=ext)
    try:
        if as_filter:
            outf = os.fdopen(fd, 'wb')
        else:
            os.close(fd)
        iname, oname = os.path.basename(file_path), os.path.basename(outfile)
        input_size = os.path.getsize(file_path)

        def repl(q: bool, r: str) -> None:
            cmd[cmd.index(q)] = r

        if not as_filter:
            repl(True, iname), repl(False, oname)
        stdin = subprocess.PIPE if as_filter else None
        stderr = subprocess.PIPE if as_filter else subprocess.STDOUT
        creationflags = subprocess.DETACHED_PROCESS if iswindows else 0
        p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=stderr, stdin=stdin, creationflags=creationflags)  # ty: ignore[no-matching-overload]
        if as_filter:
            assert p.stderr is not None
            assert p.stdout is not None
            assert p.stdin is not None
            stderr = p.stderr
            src = input_data or open(file_path, 'rb')  # ruff: ignore[open-file-with-context-handler]

            def copy(src: IO[bytes] | ReadOnlyFileBuffer, dest: IO[bytes]) -> None:
                try:
                    shutil.copyfileobj(src, dest)  # ty: ignore[invalid-argument-type]
                finally:
                    src.close(), dest.close()

            inw = Thread(name='CopyInput', target=copy, args=(src, p.stdin))
            inw.daemon = True
            inw.start()
            outw = Thread(name='CopyOutput', target=copy, args=(p.stdout, outf))
            outw.daemon = True
            outw.start()
        else:
            assert p.stdout is not None
            stderr = p.stdout
        raw = force_unicode(stderr.read())
        if p.wait() != 0:
            p.stdout.close()
            if as_filter:
                assert p.stderr is not None
                assert p.stdin is not None
                p.stderr.close()
                p.stdin.close()
            return raw
        else:
            if as_filter:
                assert p.stdin is not None
                assert p.stderr is not None
                outw.join(60.0), inw.join(60.0)
                p.stdin.close()
                p.stderr.close()
            p.stdout.close()
            try:
                sz = os.path.getsize(outfile)
            except OSError:
                sz = 0
            if sz < 1:
                return f'{cmd[0]} returned a zero size image'
            if sz < input_size:
                shutil.copystat(file_path, outfile)
                atomic_rename(outfile, file_path)
    finally:
        try:
            os.remove(outfile)
        except OSError as err:
            if err.errno != errno.ENOENT:
                raise
        try:
            os.remove(outfile + '.bak')  # optipng creates these files
        except OSError as err:
            if err.errno != errno.ENOENT:
                raise


def optimize_jpeg(file_path: str) -> str | None:
    exe = get_exe_path('jpegtran')
    cmd = [exe] + '-copy none -optimize -progressive -maxmemory 100M -outfile'.split() + [False, True]
    return run_optimizer(file_path, cmd)


def optimize_png(file_path: str, level: int = 7) -> str | None:
    "level goes from 1 to 7 with 7 being maximum compression"
    exe = get_exe_path('optipng')
    cmd = [exe] + f'-fix -clobber -strip all -o{level} -out'.split() + [False, True]
    return run_optimizer(file_path, cmd)


def run_cwebp(file_path: str, lossless: bool, q: int, m: int, metadata: str) -> str | None:
    exe = get_exe_path('cwebp')
    q = max(0, min(q, 100))
    m = max(0, min(m, 6))
    cmd = [exe] + f'-mt -metadata {metadata} -q {q} -m {m} -o'.split() + [False, True]
    if lossless:
        cmd.insert(1, '-lossless')
    return run_optimizer(file_path, cmd)


def optimize_webp(file_path: str, q: int = 100, m: int = 6, metadata: str = 'all') -> str | None:
    "metadata can be a comma seaprated list of all, none, exif, icc, xmp"
    return run_cwebp(file_path, True, q, m, metadata)


def encode_jpeg(file_path: str, quality: int = 80) -> str | None:
    from calibre.utils.speedups import ReadOnlyFileBuffer

    quality = max(0, min(100, int(quality)))
    exe = get_exe_path('cjpeg')
    cmd: list[str | bool] = [exe] + '-optimize -progressive -maxmemory 100M -quality'.split() + [str(quality)]
    if cli_only:
        data = ReadOnlyFileBuffer(image_to_data(image_from_path(file_path), fmt='PPM'))
        return run_optimizer(file_path, cmd, as_filter=True, input_data=data)
    img = QImage()
    if not img.load(file_path):
        raise ValueError(f'{file_path} is not a valid image file')
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not img.save(buf, 'PPM'):
        raise ValueError('Failed to export image to PPM')
    data = ReadOnlyFileBuffer(ba.data())
    buf.close()
    return run_optimizer(file_path, cmd, as_filter=True, input_data=data)


def encode_webp(file_path: str, quality: int = 75, m: int = 6, metadata: str = 'all') -> str | None:
    return run_cwebp(file_path, False, quality, m, metadata)


# }}}


# PIL images {{{
def align8to32(bytes: bytes, width: int, mode: str) -> bytes:
    """
    converts each scanline of data from 8 bit to 32 bit aligned
    """

    bits_per_pixel = {'1': 1, 'L': 8, 'P': 8, 'I;16': 16}[mode]

    # calculate bytes per line and the extra padding if needed
    bits_per_line = bits_per_pixel * width
    full_bytes_per_line, remaining_bits_per_line = divmod(bits_per_line, 8)
    bytes_per_line = full_bytes_per_line + (1 if remaining_bits_per_line else 0)

    extra_padding = -bytes_per_line % 4

    # already 32 bit aligned by luck
    if not extra_padding:
        return bytes

    new_data = [bytes[i * bytes_per_line : (i + 1) * bytes_per_line] + b'\x00' * extra_padding for i in range(len(bytes) // bytes_per_line)]

    return b''.join(new_data)


def convert_PIL_image_to_pixmap(im: PILImage, device_pixel_ratio: float = 1.0) -> QPixmap:
    data = None
    colortable = None
    if im.mode == 'RGBA':
        fmt = QImage.Format.Format_RGBA8888
        data = im.tobytes('raw', 'RGBA')
    elif im.mode == '1':
        fmt = QImage.Format.Format_Mono
    elif im.mode == 'L':
        fmt = QImage.Format.Format_Indexed8
        colortable = [qRgba(i, i, i, 255) & 0xFFFFFFFF for i in range(256)]
    elif im.mode == 'P':
        fmt = QImage.Format.Format_Indexed8
        palette = im.getpalette() or []
        colortable = [qRgba(*palette[i : i + 3], 255) & 0xFFFFFFFF for i in range(0, len(palette), 3)]
    elif im.mode == 'I;16':
        im = im.point(lambda i: i * 256)
        fmt = QImage.Format.Format_Grayscale16
    else:
        fmt = QImage.Format.Format_RGBX8888
        data = im.convert('RGBA').tobytes('raw', 'RGBA')

    size = im.size
    data = data or align8to32(im.tobytes(), size[0], im.mode)
    qimg = QImage(data, size[0], size[1], fmt)
    if device_pixel_ratio != 1.0:
        qimg.setDevicePixelRatio(device_pixel_ratio)
    if colortable:
        qimg.setColorTable(colortable)
    return QPixmap.fromImage(qimg)


def read_xmp_from_pil_image(im: PILImage) -> str | bytes:
    fmt = (im.format or '').lower()
    xml: str | bytes = ''
    if fmt == 'jpeg':
        for segment, content in im.applist:  # ty: ignore[missing-attribute]
            if segment == 'APP1':
                marker, xmp_tags = content.split(b'\x00')[:2]
                if marker == b'http://ns.adobe.com/xap/1.0/':
                    xml = xmp_tags
                    break
    elif fmt == 'png':
        xml = im.info.get('XML:com.adobe.xmp', '')
    elif fmt == 'webp':
        xml = im.info.get('xmp', '')
    elif fmt == 'tiff':
        xml = im.tag_v2.get(700, '')  # ty: ignore[missing-attribute]
    return xml


def read_text_from_container(container: _Element, target_lang: str | None = '') -> str:
    lang_map = {}
    for li in container.xpath('descendant::*[local-name()="li"]'):
        if li.text:
            lang = li.attrib.get('{http://www.w3.org/XML/1998/namespace}lang', 'x-default')
            lang_map[lang] = li.text
    if not target_lang and 'x-default' in lang_map:
        return lang_map['x-default']
    if target_lang in lang_map:
        return lang_map[target_lang]
    from calibre.utils.localization import canonicalize_lang

    target_lang = canonicalize_lang(target_lang)
    if target_lang:
        for lang, ans in lang_map.items():
            if canonicalize_lang(lang) == target_lang:
                return ans
    return lang_map.get('x-default', '')


def read_alt_text_from_xmp(xmp: str | bytes, target_lang: str = '') -> str:
    from lxml import etree

    from calibre.utils.xml_parse import safe_xml_fromstring

    try:
        root = safe_xml_fromstring(xmp)
    except Exception:
        return ''
    # print(etree.tostring(root, encoding='utf-8', pretty_print=True).decode())
    for a in root.xpath('//*[local-name()="AltTextAccessibility"]'):
        if ans := read_text_from_container(a, target_lang):
            return ans

    for d in etree.XPath('//dc:description', namespaces={'dc': 'http://purl.org/dc/elements/1.1/'})(root):
        if ans := read_text_from_container(d, target_lang):
            return ans
    return ''


def read_alt_text(pil_im_or_path: str | PILImage, target_lang: str = '') -> str:
    if isinstance(pil_im_or_path, str):
        from PIL import Image

        im = Image.open(pil_im_or_path)
    else:
        im = pil_im_or_path
    xmp = read_xmp_from_pil_image(im)
    if xmp:
        if alt := read_alt_text_from_xmp(xmp, target_lang).strip():
            return alt
    exif = im.getexif()
    if exif:
        if desc := exif.get(270):
            return desc.strip()
    return ''


# }}}


if cli_only:
    # Keep the public image helpers shared by metadata, library and conversion code.
    from calibre.utils.img_cli import (  # noqa: F401,F811
        add_borders_to_image,
        blend_image,
        blend_on_canvas,
        clone_image,
        create_canvas,
        crop_image,
        despeckle_image,
        eink_dither_image,
        flip_image,
        gaussian_blur_image,
        gaussian_sharpen_image,
        grayscale_image,
        image_and_format_from_data,
        image_from_data,
        image_from_path,
        image_from_x,
        image_has_transparent_pixels,
        image_to_data,
        normalize_image,
        null_image,
        overlay_image,
        quantize_image,
        remove_borders_from_image,
        resize_image,
        resize_to_fit,
        rotate_image,
        save_cover_data_to,
        scale_image,
        set_image_allocation_limit,
        set_image_opacity,
        texture_image,
    )


def test() -> None:  # {{{
    from glob import glob

    from calibre import CurrentDir
    from calibre.ptempfile import TemporaryDirectory

    img = image_from_data(I('lt.png', data=True, allow_user_override=False))
    with TemporaryDirectory() as tdir, CurrentDir(tdir):
        save_image(img, 'test.jpg')
        ret = optimize_jpeg('test.jpg')
        if ret is not None:
            raise SystemExit(f'optimize_jpeg failed: {ret}')
        ret = encode_jpeg('test.jpg')
        if ret is not None:
            raise SystemExit(f'encode_jpeg failed: {ret}')
        shutil.copyfile(I('lt.png'), 'test.png')
        ret = optimize_png('test.png')
        if ret is not None:
            raise SystemExit(f'optimize_png failed: {ret}')
        if glob('*.bak'):
            raise SystemExit('Spurious .bak files left behind')
        save_image(img, 'test.webp', compression_quality=100)
        ret = optimize_webp('test.webp')
        if ret is not None:
            raise SystemExit(f'optimize_webp failed: {ret}')
    quantize_image(img)
    oil_paint_image(img)
    gaussian_sharpen_image(img)
    gaussian_blur_image(img)
    despeckle_image(img)
    remove_borders_from_image(img)
    image_to_data(img, fmt='GIF')
    p = subprocess.Popen(
        [get_exe_path('JxrDecApp'), '-h'],
        creationflags=subprocess.DETACHED_PROCESS if iswindows else 0,
        stdout=subprocess.PIPE,
    )
    raw, _ = p.communicate()
    p.wait()
    if b'JPEG XR Decoder Utility' not in raw:
        raise SystemExit('Failed to run JxrDecApp')


# }}}

if __name__ == '__main__':  # {{{
    args = sys.argv[1:]
    infile = args.pop(0)
    with open(infile, 'rb') as f:
        img = image_from_data(f.read())
    func = globals()[args[0]]
    kw = {}
    args.pop(0)
    outf = None
    while args:
        k = args.pop(0)
        if '=' in k:
            n, v = k.partition('=')[::2]
            if v in ('True', 'False'):
                v = v == 'True'
            try:
                v = int(v)
            except Exception:
                try:
                    v = float(v)
                except Exception:
                    pass
            kw[n] = v
        else:
            outf = k
    if outf is None:
        bn = os.path.basename(infile)
        outf = bn.rpartition('.')[0] + '.' + '-output' + bn.rpartition('.')[-1]
    img = func(img, **kw)
    with open(outf, 'wb') as f:
        f.write(image_to_data(img, fmt=outf.rpartition('.')[-1]))
# }}}
