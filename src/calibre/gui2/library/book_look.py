#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

# Draw covers in the Cover grid so that they look like physical books, with a
# shaded spine, rounded page edges and a soft drop shadow. The shadow, spine
# shading and clip path are rendered once per cover size and cached, so that
# painting a cover costs only a few unscaled blits and a clip more than
# painting it plainly. The thumbnail cache is not affected.

import math
from typing import TYPE_CHECKING, NamedTuple

from qt.core import QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPixmap, QPointF, QRadialGradient, QRect, QRectF, Qt

if TYPE_CHECKING:
    import unittest

# Stops for the spine shading as (position across the spine, (r, g, b, alpha)).
# The spine occupies the left SPINE_FRACTION of the cover width.
SPINE_FRACTION = 0.2
SPINE_STOPS = (
    (0.00, (0, 0, 0, 0.20)),
    (0.05, (255, 255, 255, 0.30)),
    (0.30, (0, 0, 0, 0.0)),
    (0.40, (0, 0, 0, 0.15)),
    (0.45, (255, 255, 255, 0.20)),
    (1.00, (0, 0, 0, 0.0)),
)
# Blur radius of the shadow as a fraction of the cover width
SHADOW_FRACTION = 0.06
# Opacity of the shadow at 100% strength
MAX_SHADOW_ALPHA = 0.8
# Corner radii as a fraction of the cover width, used when the user has not
# set a cover corner radius
PAGE_CORNER_FRACTION = 0.03
SPINE_CORNER_FACTOR = 1 / 3


class Padding(NamedTuple):
    left: int = 0
    top: int = 0
    right: int = 0
    bottom: int = 0


def shadow_alpha(t: float) -> float:
    # Smooth falloff from 1 at t=0 to 0 at t=1, approximating a gaussian blur
    t = max(0.0, min(1.0, t))
    return 1 - t * t * (3 - 2 * t)


def book_path(r: QRectF, spine_radius: float, page_radius: float) -> QPainterPath:
    # A rectangle with spine_radius corners on the left and page_radius corners on the right
    p = QPainterPath()
    rs = min(spine_radius, r.width() / 2, r.height() / 2)
    re = min(page_radius, r.width() / 2, r.height() / 2)
    x0, y0, x1, y1 = r.left(), r.top(), r.right(), r.bottom()
    p.moveTo(x0 + rs, y0)
    p.lineTo(x1 - re, y0)
    if re > 0:
        p.arcTo(QRectF(x1 - 2 * re, y0, 2 * re, 2 * re), 90, -90)
    p.lineTo(x1, y1 - re)
    if re > 0:
        p.arcTo(QRectF(x1 - 2 * re, y1 - 2 * re, 2 * re, 2 * re), 0, -90)
    p.lineTo(x0 + rs, y1)
    if rs > 0:
        p.arcTo(QRectF(x0, y1 - 2 * rs, 2 * rs, 2 * rs), 270, -90)
    p.lineTo(x0, y0 + rs)
    if rs > 0:
        p.arcTo(QRectF(x0, y0, 2 * rs, 2 * rs), 180, -90)
    p.closeSubpath()
    return p


def page_corner_radius(width: float, height: float, radius: float, unit: str) -> float:
    if radius > 0:
        if unit == '%':
            # Matches Qt.SizeMode.RelativeSize as used by clip_border_radius()
            return radius / 100 * min(width, height) / 2
        return radius
    return PAGE_CORNER_FRACTION * width


class Decorations(NamedTuple):
    shadow: tuple[tuple[QPointF, QPixmap], ...]
    spine: QPixmap
    clip_path: QPainterPath


class BookLook:
    """
    Paints covers like physical books. Create one per cover size, i.e.,
    whenever the size of the covers in the grid changes. shadow_strength is
    a percentage, zero means no shadow.
    """

    max_cache_size = 64

    def __init__(self, cover_width: int, shadow_strength: int) -> None:
        self.shadow_strength = max(0, min(100, shadow_strength))
        self.shadow_opacity = MAX_SHADOW_ALPHA * self.shadow_strength / 100
        # The shadow is a rectangle that is offset down and to the left of
        # the cover (light falls from the top right, the spine is on the
        # left). It has a solid core that is entirely hidden under the
        # cover, which fades out over falloff pixels.
        r = max(2.0, SHADOW_FRACTION * cover_width) if self.shadow_opacity > 0 else 0.0
        self.shadow_offset = r / 2
        self.shadow_inset = r / 2
        self.shadow_falloff = 1.5 * r
        # How far the shadow extends beyond the cover on each side
        near = math.ceil(self.shadow_falloff - self.shadow_inset - self.shadow_offset)
        far = math.ceil(self.shadow_falloff - self.shadow_inset + self.shadow_offset)
        self.padding = Padding(far, near, near, far) if r > 0 else Padding()
        self.nine_patch_cache: dict[float, QPixmap] = {}
        self.cache: dict[tuple[int, int, float, float, str], Decorations] = {}

    def nine_patch(self, dpr: float) -> QPixmap:
        # A radial gradient centered on a single pixel of solid shadow. The
        # corners are the quadrants and the edges are the middle row and
        # column, stretched as needed.
        ans = self.nine_patch_cache.get(dpr)
        if ans is None:
            fall = math.ceil(self.shadow_falloff * dpr)
            sz = 2 * fall + 1
            img = QImage(sz, sz, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(Qt.GlobalColor.transparent)
            g = QRadialGradient(sz / 2, sz / 2, fall + 0.5)
            steps = 16
            for i in range(steps + 1):
                t = i / steps
                g.setColorAt(t, QColor(0, 0, 0, round(255 * self.shadow_opacity * shadow_alpha(t))))
            p = QPainter(img)
            try:
                p.fillRect(img.rect(), g)
            finally:
                p.end()
            ans = self.nine_patch_cache[dpr] = QPixmap.fromImage(img)
        return ans

    def render_shadow(self, width: int, height: int, dpr: float) -> tuple[tuple[QPointF, QPixmap], ...]:
        # Render the shadow for a cover of the specified size (in device
        # pixels) and return the parts of it not hidden by the cover as
        # (offset from top left of cover, pixmap) pairs in logical pixels.
        pm = self.nine_patch(dpr)
        f = (pm.width() - 1) // 2
        pad = self.padding
        pl, pt, pr, pb = (math.ceil(x * dpr) for x in pad)
        inset, offset = self.shadow_inset * dpr, self.shadow_offset * dpr
        img = QImage(width + pl + pr, height + pt + pb, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        core = QRectF(pl - offset + inset, pt + offset + inset, width - 2 * inset, height - 2 * inset)
        if core.width() <= 0 or core.height() <= 0:
            return ()
        p = QPainter(img)
        try:
            ol, ot = core.left() - f, core.top() - f
            cr, cb = core.right(), core.bottom()
            cw, ch = core.width(), core.height()
            for tx, ty, sx, sy in ((ol, ot, 0, 0), (cr, ot, f + 1, 0), (ol, cb, 0, f + 1), (cr, cb, f + 1, f + 1)):
                p.drawPixmap(QRectF(tx, ty, f, f), pm, QRectF(sx, sy, f, f))
            p.drawPixmap(QRectF(core.left(), ot, cw, f), pm, QRectF(f, 0, 1, f))
            p.drawPixmap(QRectF(core.left(), cb, cw, f), pm, QRectF(f, f + 1, 1, f))
            p.drawPixmap(QRectF(ol, core.top(), f, ch), pm, QRectF(0, f, f, 1))
            p.drawPixmap(QRectF(cr, core.top(), f, ch), pm, QRectF(f + 1, f, f, 1))
            p.fillRect(core, QColor(0, 0, 0, round(255 * self.shadow_opacity)))
        finally:
            p.end()
        # Split into four strips around the cover so that the area under
        # the cover is not blended needlessly
        ans = []
        for x, y, w, h in (
            (0, 0, pl, img.height()),  # left
            (pl, 0, width, pt),  # top
            (pl + width, 0, pr, img.height()),  # right
            (pl, pt + height, width, pb),  # bottom
        ):
            if w > 0 and h > 0:
                strip = QPixmap.fromImage(img.copy(x, y, w, h))
                strip.setDevicePixelRatio(dpr)
                ans.append((QPointF((x - pl) / dpr, (y - pt) / dpr), strip))
        return tuple(ans)

    def render_spine(self, width: int, height: int, dpr: float, clip_path: QPainterPath) -> QPixmap:
        # The spine is an overlay on the cover, so the rounded corners can be
        # baked into it, avoiding the need to clip when drawing it.
        img = QImage(max(1, round(width * SPINE_FRACTION)), height, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        img.setDevicePixelRatio(dpr)
        lw = width * SPINE_FRACTION / dpr
        g = QLinearGradient(0, 0, lw, 0)
        for pos, (r, gr, b, a) in SPINE_STOPS:
            g.setColorAt(pos, QColor(r, gr, b, round(255 * a)))
        p = QPainter(img)
        try:
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(g)
            p.drawPath(clip_path)
        finally:
            p.end()
        return QPixmap.fromImage(img)

    def decorations(self, cover: QRect, dpr: float, corner_radius: float, corner_radius_unit: str) -> Decorations:
        width, height = round(cover.width() * dpr), round(cover.height() * dpr)
        key = width, height, dpr, corner_radius, corner_radius_unit
        ans = self.cache.get(key)
        if ans is None:
            if len(self.cache) >= self.max_cache_size:
                self.cache.clear()
            re = page_corner_radius(cover.width(), cover.height(), corner_radius, corner_radius_unit)
            path = book_path(QRectF(0, 0, cover.width(), cover.height()), re * SPINE_CORNER_FACTOR, re)
            shadow = self.render_shadow(width, height, dpr) if self.shadow_opacity > 0 else ()
            ans = self.cache[key] = Decorations(shadow, self.render_spine(width, height, dpr, path), path)
        return ans

    def paint(self, painter: QPainter, rect: QRect, pixmap: QPixmap, corner_radius: float, corner_radius_unit: str) -> None:
        dev = painter.device()
        dpr = dev.devicePixelRatioF() if dev is not None else 1.0
        d = self.decorations(rect, dpr, corner_radius, corner_radius_unit)
        painter.save()
        try:
            painter.translate(rect.topLeft())
            for pos, strip in d.shadow:
                painter.drawPixmap(pos, strip)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setClipPath(d.clip_path)
            painter.drawPixmap(QRect(0, 0, rect.width(), rect.height()), pixmap)
            painter.restore()
            painter.drawPixmap(0, 0, d.spine)
        finally:
            painter.restore()


def pixel_at(img: QImage, x: float, y: float) -> QColor:
    dpr = img.devicePixelRatio()
    return img.pixelColor(round(x * dpr), round(y * dpr))


def run_tests_in_worker() -> None:
    # Needs a QGuiApplication, so run in a worker process
    from qt.core import QGuiApplication

    app = QGuiApplication([])
    color = QColor(20, 40, 160)
    w, h = 150, 200
    full = BookLook(w, 100)
    pad = full.padding
    # The shadow falls down and to the left
    assert pad.left > pad.right > 0 and pad.bottom > pad.top > 0, pad
    assert pad.left == pad.bottom and pad.top == pad.right, pad
    assert BookLook(w, 0).padding == Padding()
    for dpr in (1.0, 2.0):
        for bl in (full, BookLook(w, 0)):
            cover = QImage(round(w * dpr), round(h * dpr), QImage.Format.Format_RGB32)
            cover.fill(color)
            pm = QPixmap.fromImage(cover)
            pm.setDevicePixelRatio(dpr)
            canvas = QImage(round((w + 40) * dpr), round((h + 40) * dpr), QImage.Format.Format_ARGB32_Premultiplied)
            canvas.setDevicePixelRatio(dpr)
            canvas.fill(Qt.GlobalColor.transparent)
            p = QPainter(canvas)
            try:
                rect = QRect(20, 20, w, h)
                bl.paint(p, rect, pm, 0, 'px')
                # decorations are cached per cover size
                assert bl.decorations(rect, dpr, 0, 'px') is bl.decorations(rect, dpr, 0, 'px')
            finally:
                p.end()

            def px(x: float, y: float, canvas: QImage = canvas) -> QColor:
                return pixel_at(canvas, x, y)

            ctx = f'dpr={dpr} shadow={bl.shadow_strength}'
            assert px(20 + w / 2, 20 + h / 2) == color, ctx  # middle of the cover is untouched
            assert px(20 + w - 0.5, 20.5).alpha() < 128, ctx  # rounded corner on the page side
            assert px(20 + 0.06 * w * SPINE_FRACTION, 20 + h / 2) != color, ctx  # spine shading
            assert px(2, 2).alpha() == 0, ctx  # nothing far away from the cover
            beside = px(20 - pad.left / 2, 20 + h / 2).alpha()
            below = px(20 + w / 2, 20 + h + pad.bottom / 2).alpha()
            if bl.shadow_opacity > 0:
                assert beside > 0 and below > 0, ctx
                assert px(20 - pad.left / 4, 20 + h / 2).alpha() > beside, ctx  # shadow fades out
            else:
                assert beside == 0 and below == 0, ctx
    del app


def find_tests() -> unittest.TestSuite:
    import subprocess
    import unittest

    class TestBookLook(unittest.TestCase):
        def test_book_look(self) -> None:
            from calibre.utils.ipc.simple_worker import start_pipe_worker

            process = start_pipe_worker(
                'from calibre.gui2.library.book_look import run_tests_in_worker; run_tests_in_worker()',
                env={'QT_QPA_PLATFORM': 'offscreen'},
                stderr=subprocess.STDOUT,
            )
            try:
                output = process.communicate(timeout=60)[0]
                self.assertEqual(process.returncode, 0, output.decode('utf-8', 'replace'))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(10)

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestBookLook)
