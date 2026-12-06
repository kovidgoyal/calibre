# License: GPLv3

"""Raster image operations for the CLI bundle."""

import os
from io import BytesIO

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from calibre import fit_image
from calibre.utils.config_base import tweaks
from calibre.utils.resources import get_path


class Raster:
    # A few older conversion plugins use the image's width and height methods.
    def __init__(self, image):
        self.pil = image

    def width(self):
        return self.pil.width

    def height(self):
        return self.pil.height

    def isNull(self):
        return not all(self.pil.size)

    def colorTable(self):
        return self.pil.getpalette() or []


def image_and_format_from_data(data):
    try:
        with Image.open(BytesIO(data)) as im:
            return Raster(ImageOps.exif_transpose(im)), im.format
    except (OSError, ValueError) as err:
        from calibre.utils.img import NotImage

        raise NotImage(f'Could not decode image: {err}') from err


def image_from_data(data):
    if isinstance(data, Raster):
        return data
    return image_and_format_from_data(data)[0]


def image_from_path(path):
    with open(path, 'rb') as f:
        return image_from_data(f.read())


def image_from_x(x):
    if isinstance(x, (str, os.PathLike)):
        return image_from_path(x)
    return image_from_data(x.read() if hasattr(x, 'read') else x)


def null_image():
    return Raster(Image.new('RGB', (0, 0)))


def clone_image(img):
    return Raster(img.pil.copy())


def create_canvas(width, height, bgcolor='#ffffff'):
    return Raster(Image.new('RGB', (int(width), int(height)), bgcolor))


def image_has_transparent_pixels(img):
    return image_from_data(img).pil.convert('RGBA').getchannel('A').getextrema()[0] < 255


def overlay_image(img, canvas=None, left=0, top=0):
    img = image_from_data(img)
    if canvas is None:
        canvas = create_canvas(img.width(), img.height())
    rgba = img.pil.convert('RGBA')
    canvas.pil.paste(rgba, (int(left), int(top)), rgba)
    return canvas


def blend_image(img, bgcolor='#ffffff'):
    img = image_from_data(img)
    return overlay_image(img, create_canvas(img.width(), img.height(), bgcolor))


def resize_image(img, width, height):
    return Raster(img.pil.resize((max(1, int(width)), max(1, int(height))), Image.Resampling.LANCZOS))


def resize_to_fit(img, width, height):
    img = image_from_data(img)
    scaled, w, h = fit_image(img.width(), img.height(), width, height)
    return scaled, resize_image(img, w, h) if scaled else img


def blend_on_canvas(img, width, height, bgcolor='#ffffff'):
    _, img = resize_to_fit(img, width, height)
    canvas = create_canvas(width, height, bgcolor)
    return overlay_image(img, canvas, (width - img.width()) // 2, (height - img.height()) // 2)


def image_to_data(img, compression_quality=95, fmt='JPEG', png_compression_level=9, jpeg_optimized=True, jpeg_progressive=False):
    from calibre.utils.img import normalize_format_name

    fmt = normalize_format_name(fmt).upper()
    img = image_from_data(img)
    options = {}
    if fmt == 'JPEG':
        if img.pil.mode not in ('RGB', 'L', 'CMYK'):
            img = blend_image(img)
        options.update(quality=compression_quality, optimize=jpeg_optimized, progressive=jpeg_progressive)
    elif fmt == 'PNG':
        options['compress_level'] = min(9, png_compression_level)
    elif fmt == 'WEBP':
        options['quality'] = compression_quality
    buf = BytesIO()
    img.pil.save(buf, fmt, **options)
    return buf.getvalue()


def scale_image(data, width=60, height=80, compression_quality=70, as_png=False, preserve_aspect_ratio=True):
    img = image_from_data(data)
    if preserve_aspect_ratio:
        _, img = resize_to_fit(img, width, height)
    else:
        img = resize_image(img, width, height)
    fmt = 'PNG' if as_png else 'JPEG'
    return img.width(), img.height(), image_to_data(img, compression_quality, fmt)


def save_cover_data_to(
    data, path=None, bgcolor='#ffffff', resize_to=None, compression_quality=90, minify_to=None, grayscale=False,
    eink=False, letterbox=False, letterbox_color='#000000', data_fmt='jpeg',
):
    from calibre.utils.img import normalize_format_name

    fmt = normalize_format_name(data_fmt if path is None else os.path.splitext(path)[1][1:])
    img, original_fmt = (data, '') if isinstance(data, Raster) else image_and_format_from_data(data)
    changed = fmt != normalize_format_name(original_fmt)
    if resize_to is not None:
        img = resize_image(img, *resize_to)
        changed = True
    if minify_to is None:
        minify_to = tuple(max(1, x) for x in tweaks['maximum_cover_size'])
    if letterbox:
        img = blend_on_canvas(img, *minify_to, bgcolor=letterbox_color)
        changed = True
    else:
        scaled, img = resize_to_fit(img, *minify_to)
        changed |= scaled
    if image_has_transparent_pixels(img):
        img = blend_image(img, bgcolor)
        changed = True
    if grayscale:
        img = grayscale_image(img)
        changed = True
    if eink:
        img = eink_dither_image(img)
        changed = True
    result = image_to_data(img, compression_quality, fmt, compression_quality // 10) if changed else data
    if path is None:
        return result
    with open(path, 'wb') as f:
        f.write(result)


def add_borders_to_image(img, left=0, top=0, right=0, bottom=0, border_color='#ffffff'):
    return Raster(ImageOps.expand(image_from_data(img).pil, (left, top, right, bottom), fill=border_color))


def remove_borders_from_image(img, fuzz=None):
    img = image_from_data(img)
    rgb = img.pil.convert('RGB')
    bg = Image.new('RGB', rgb.size, rgb.getpixel((0, 0)))
    diff = ImageChops.difference(rgb, bg)
    box = diff.convert('L').point(lambda value: 255 if value > (fuzz or 0) else 0).getbbox()
    return Raster(img.pil.crop(box)) if box else img


def crop_image(img, x, y, width, height):
    return Raster(image_from_data(img).pil.crop((int(x), int(y), int(x + width), int(y + height))))


def grayscale_image(img):
    return Raster(ImageOps.grayscale(image_from_data(img).pil))


def set_image_opacity(img, alpha=0.5):
    rgba = image_from_data(img).pil.convert('RGBA')
    rgba.putalpha(rgba.getchannel('A').point(lambda value: int(value * alpha)))
    return Raster(rgba)


def flip_image(img, horizontal=False, vertical=False):
    im = image_from_data(img).pil
    if horizontal:
        im = ImageOps.mirror(im)
    if vertical:
        im = ImageOps.flip(im)
    return Raster(im)


def rotate_image(img, degrees):
    return Raster(image_from_data(img).pil.rotate(-degrees, expand=True))


def gaussian_sharpen_image(img, radius=0, sigma=3, high_quality=True):
    return Raster(image_from_data(img).pil.filter(ImageFilter.UnsharpMask(radius or sigma)))


def gaussian_blur_image(img, radius=-1, sigma=3):
    return Raster(image_from_data(img).pil.filter(ImageFilter.GaussianBlur(sigma if radius < 0 else radius)))


def despeckle_image(img):
    return Raster(image_from_data(img).pil.filter(ImageFilter.MedianFilter()))


def normalize_image(img):
    return Raster(ImageOps.autocontrast(blend_image(img).pil))


def quantize_image(img, max_colors=256, dither=True, palette=''):
    method = Image.Dither.FLOYDSTEINBERG if dither else Image.Dither.NONE
    return Raster(blend_image(img).pil.quantize(colors=max_colors, dither=method))


def eink_dither_image(img):
    return Raster(ImageOps.posterize(blend_image(img).pil.convert('RGB'), 4).convert('L'))


def texture_image(canvas, texture):
    for y in range(0, canvas.height(), texture.height()):
        for x in range(0, canvas.width(), texture.width()):
            overlay_image(texture, canvas, x, y)
    return canvas


def set_image_allocation_limit(size_in_mb=1024):
    # Pillow's own decompression limit applies before we decode pixel data.
    Image.MAX_IMAGE_PIXELS = size_in_mb * 1024 * 1024 // 4


def create_cover(title, authors, series='', output_format='jpeg'):
    image = create_canvas(600, 800, '#242c40')
    draw = ImageDraw.Draw(image.pil)
    font_path = get_path('fonts/liberation/LiberationSans-Regular.ttf')
    for y, text, size in ((160, title, 42), (380, authors, 26), (530, series, 20)):
        font = ImageFont.truetype(font_path, size)
        # Break titles on whitespace and constrain long lines to the cover width.
        words = (text or '').split()
        line = ''
        for word in words:
            next_line = f'{line} {word}'.strip()
            if line and font.getlength(next_line) > 500:
                draw.text((50, y), line, font=font, fill='white')
                y += size + 10
                line = word
            else:
                line = next_line
        draw.text((50, y), line, font=font, fill='white')
    return image_to_data(image, fmt=output_format)
