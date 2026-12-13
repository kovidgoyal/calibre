#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

from typing import TYPE_CHECKING

from calibre import fit_image

if TYPE_CHECKING:
    import unittest
    from io import BytesIO
    from optparse import Values

    from PIL import Image

    from calibre.ebooks.conversion.plumber import OptionValues
    from calibre.ebooks.oeb.base import OEBBook


class RescaleImages:
    "Rescale all images to fit inside given screen size"

    def __init__(self, check_colorspaces: bool = False) -> None:
        self.check_colorspaces = check_colorspaces

    def __call__(self, oeb: OEBBook, opts: Values | OptionValues, max_size: str = 'profile') -> None:

        self.oeb, self.opts, self.log = oeb, opts, oeb.log
        self.rescale(max_size)

    def rescale(self, max_size: str = 'profile') -> None:
        from io import BytesIO

        from PIL import Image, ImageOps

        is_image_collection = getattr(self.opts, 'is_image_collection', False)

        if is_image_collection:
            page_width, page_height = self.opts.dest.comic_screen_size
        else:
            page_width, page_height = self.opts.dest.width, self.opts.dest.height
            page_width -= (self.opts.margin_left + self.opts.margin_right) * self.opts.dest.dpi / 72
            page_height -= (self.opts.margin_top + self.opts.margin_bottom) * self.opts.dest.dpi / 72

        no_scale_size = 99999999999
        if max_size == 'none':
            page_width = page_height = no_scale_size
        elif max_size != 'profile':
            w, __, h = max_size.strip().lower().partition('x')
            try:
                page_width = int(w.strip())
            except Exception:
                page_width = no_scale_size
            if page_width <= 0:
                page_width = no_scale_size
            try:
                page_height = int(h.strip())
            except Exception:
                page_height = no_scale_size
            if page_height <= 0:
                page_height = no_scale_size
        for item in self.oeb.manifest:
            if item.media_type.startswith('image'):
                raw = item.data
                if hasattr(raw, 'xpath') or not raw:
                    # Probably an svg image
                    continue
                try:
                    assert isinstance(raw, bytes)  # BytesIO() raised TypeError for anything else
                    img = Image.open(BytesIO(raw))
                except Exception:
                    continue
                # Save the rescaled image in the same format, so that it
                # matches the media type and filename of the item and keeps
                # any transparency
                fmt = img.format
                try:
                    # Apply the EXIF orientation so that the image is fitted
                    # and saved as displayed, as the orientation tag is not
                    # preserved when saving
                    if not getattr(img, 'is_animated', False) and img.getexif().get(0x0112, 1) != 1:
                        img = ImageOps.exif_transpose(img)
                except Exception:
                    self.log.exception(f'Failed to apply the EXIF orientation of image: {item.href}')
                width, height = img.size
                converted = False

                try:
                    if self.check_colorspaces and img.mode == 'CMYK':
                        self.log.warn(f'The image {item.href} is in the CMYK colorspace, converting it to RGB as Adobe Digital Editions cannot display CMYK')
                        img = img.convert('RGB')
                        converted = True
                except Exception:
                    self.log.exception(f'Failed to convert image {item.href} from CMYK to RGB')

                scaled, new_width, new_height = fit_image(width, height, page_width, page_height)
                if scaled and not fmt:
                    self.log.warn(f'Not rescaling image of unknown format: {item.href}')
                elif (scaled or converted) and fmt:
                    new_width = max(1, new_width)
                    new_height = max(1, new_height)
                    if scaled:
                        self.log(f'Rescaling image from {width}x{height} to {new_width}x{new_height}', item.href)
                    buf = BytesIO()
                    try:
                        if not scaled:
                            img.save(buf, fmt)
                        elif getattr(img, 'is_animated', False):
                            save_animated_image(img, (new_width, new_height), buf, fmt)
                        else:
                            img = img.resize((new_width, new_height))
                            img.save(buf, fmt)
                    except Exception:
                        self.log.exception(f'Failed to rescale image: {item.href}')
                    else:
                        item.data = buf.getvalue()
                        item.unload_data_from_memory()


def save_animated_image(img: Image.Image, size: tuple[int, int], dest: BytesIO, fmt: str) -> None:
    "Resize all frames of an animated image, preserving frame durations, disposal and looping"
    from PIL import ImageSequence

    frames: list[Image.Image] = []
    durations: list[int] = []
    disposals: list[int] = []
    for frame in ImageSequence.Iterator(img):
        durations.append(int(frame.info.get('duration', 0)))
        disposals.append(int(getattr(frame, 'disposal_method', 0)))
        frames.append(frame.resize(size))
    kw: dict[str, object] = {'duration': durations}
    if 'loop' in img.info:
        kw['loop'] = img.info['loop']
    if fmt == 'GIF':
        kw['disposal'] = disposals
    frames[0].save(dest, fmt, save_all=True, append_images=frames[1:], **kw)


def find_tests() -> unittest.TestSuite:
    import unittest
    from io import BytesIO
    from optparse import Values

    from PIL import Image

    from calibre.ebooks.oeb.base import OEBBook
    from calibre.utils.logging import Log

    class RescaleImagesTest(unittest.TestCase):
        def test_rescaled_images_keep_their_format(self) -> None:
            oeb = OEBBook(Log(level=Log.ERROR))
            images = {
                'rgb.webp': ('image/webp', 'WEBP', Image.new('RGB', (800, 400), (255, 0, 0))),
                'rgba.webp': ('image/webp', 'WEBP', Image.new('RGBA', (800, 400), (255, 0, 0, 0))),
                'rgb.png': ('image/png', 'PNG', Image.new('RGB', (800, 400), (255, 0, 0))),
            }
            for href, (mt, fmt, img) in images.items():
                buf = BytesIO()
                img.save(buf, fmt)
                oeb.manifest.add(href, href, mt, data=buf.getvalue())
            dest = Values({'width': 600, 'height': 800, 'dpi': 72})
            opts = Values({'is_image_collection': False, 'dest': dest, 'margin_left': 0, 'margin_right': 0, 'margin_top': 0, 'margin_bottom': 0})
            RescaleImages()(oeb, opts, max_size='100x200')
            for href, (mt, fmt, img) in images.items():
                data = oeb.manifest.hrefs[href].data
                assert isinstance(data, bytes)
                out = Image.open(BytesIO(data))
                self.assertEqual((out.format, out.size, out.mode), (fmt, (100, 50), img.mode), href)

        def test_rescaled_animated_images_keep_all_frames(self) -> None:
            oeb = OEBBook(Log(level=Log.ERROR))
            frames = [Image.new('RGB', (40, 40), c) for c in ('white', 'black')]
            buf = BytesIO()
            frames[0].save(buf, 'GIF', save_all=True, append_images=frames[1:], duration=[100, 300], loop=0)
            oeb.manifest.add('anim', 'anim.gif', 'image/gif', data=buf.getvalue())
            dest = Values({'width': 600, 'height': 800, 'dpi': 72})
            opts = Values({'is_image_collection': False, 'dest': dest, 'margin_left': 0, 'margin_right': 0, 'margin_top': 0, 'margin_bottom': 0})
            RescaleImages()(oeb, opts, max_size='20x20')
            data = oeb.manifest.hrefs['anim.gif'].data
            assert isinstance(data, bytes)
            out = Image.open(BytesIO(data))
            self.assertEqual((out.format, out.size, getattr(out, 'n_frames', 1), out.info.get('loop')), ('GIF', (20, 20), 2, 0))
            out.seek(1)
            self.assertEqual(out.info['duration'], 300)

        def test_cmyk_images_converted_without_rescaling(self) -> None:
            oeb = OEBBook(Log(level=Log.ERROR))
            buf = BytesIO()
            Image.new('CMYK', (40, 20)).save(buf, 'JPEG')
            oeb.manifest.add('cmyk', 'cmyk.jpg', 'image/jpeg', data=buf.getvalue())
            dest = Values({'width': 600, 'height': 800, 'dpi': 72})
            opts = Values({'is_image_collection': False, 'dest': dest, 'margin_left': 0, 'margin_right': 0, 'margin_top': 0, 'margin_bottom': 0})
            RescaleImages(check_colorspaces=True)(oeb, opts, max_size='100x100')
            data = oeb.manifest.hrefs['cmyk.jpg'].data
            assert isinstance(data, bytes)
            out = Image.open(BytesIO(data))
            self.assertEqual((out.format, out.size, out.mode), ('JPEG', (40, 20), 'RGB'))

        def test_rescaled_images_keep_exif_orientation(self) -> None:
            oeb = OEBBook(Log(level=Log.ERROR))
            img = Image.new('RGB', (240, 120), 'white')
            img.paste((0, 0, 255), (0, 0, 120, 120))
            exif = Image.Exif()
            exif[0x0112] = 6
            buf = BytesIO()
            img.save(buf, 'JPEG', exif=exif)
            oeb.manifest.add('rot', 'rot.jpg', 'image/jpeg', data=buf.getvalue())
            dest = Values({'width': 600, 'height': 800, 'dpi': 72})
            opts = Values({'is_image_collection': False, 'dest': dest, 'margin_left': 0, 'margin_right': 0, 'margin_top': 0, 'margin_bottom': 0})
            RescaleImages()(oeb, opts, max_size='100x100')
            data = oeb.manifest.hrefs['rot.jpg'].data
            assert isinstance(data, bytes)
            out = Image.open(BytesIO(data))
            self.assertEqual(out.size, (50, 100))
            self.assertEqual(out.getexif().get(0x0112, 1), 1)
            px = out.convert('RGB').getpixel((25, 10))
            assert isinstance(px, tuple)
            self.assertGreater(px[2], 200)
            self.assertLess(px[0], 50)

    return unittest.defaultTestLoader.loadTestsFromTestCase(RescaleImagesTest)
