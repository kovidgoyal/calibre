#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

# Page flip animation for paged mode in the E-book viewer. A flip needs more
# than the two images (before and after the turn) that the View Transitions
# API used for the other page turn animations provides, so it is drawn by Qt
# using screenshots of the web view. The page curls from its bottom outer
# corner, the curling part is drawn by folding the page along a moving line,
# with shading to make the paper look curved.

import math
import time
from typing import TYPE_CHECKING, Literal, NamedTuple

from qt.core import (
    QBrush,
    QColor,
    QEasingCurve,
    QEvent,
    QLinearGradient,
    QObject,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QPointF,
    QPolygonF,
    QRectF,
    Qt,
    QTimer,
    QTransform,
    QVariantAnimation,
    QWidget,
    sip,
)

if TYPE_CHECKING:
    from unittest import TestSuite

# Maximum time to wait between taking the screenshot of the old page and
# being told to animate, after which the frozen old page is removed
SAFETY_TIMEOUT = 5000
# Frames rendered by the web view during this initial period of an animation
# replace the screenshot of the new page, as the page is rendered
# asynchronously and the first screenshot can be of a stale frame
FRAME_REFRESH_PERIOD = 300


class TurnParams(NamedTuple):
    mode: Literal['flip', 'slide']
    forward: bool
    rtl: bool
    spread: bool
    dx: float
    dy: float
    duration: int
    # The text area, inside the page margins, before and after the turn
    old_rect: QRectF
    new_rect: QRectF
    # The whole page, including the header, footer and margins, before and
    # after the turn
    old_page_rect: QRectF
    new_page_rect: QRectF


class Piece(NamedTuple):
    # A part of a screenshot that turns around a vertical hinge
    source: QRectF  # in widget coordinates
    hinge: float  # x coordinate of the hinge
    side: int  # 1 if the piece is to the right of the hinge, -1 if to the left


def as_number(val: object, default: float = 0) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        return float(val)
    return default


def rect_from_js(val: object, fallback: QRectF) -> QRectF:
    if isinstance(val, (list, tuple)) and len(val) == 4:
        x, y, w, h = (as_number(v) for v in val)
        if w > 0 and h > 0:
            return QRectF(x, y, w, h)
    return fallback


def parse_turn_data(data: object, full: QRectF) -> TurnParams | None:
    if not isinstance(data, dict):
        return None
    mode = data.get('mode')
    if mode not in ('flip', 'slide'):
        return None
    duration = int(max(50, min(as_number(data.get('duration'), 300), 5000)))
    old_rect = rect_from_js(data.get('old_rect'), full)
    new_rect = rect_from_js(data.get('new_rect'), full)
    return TurnParams(
        mode='flip' if mode == 'flip' else 'slide',
        forward=bool(data.get('forward')),
        rtl=bool(data.get('rtl')),
        spread=bool(data.get('spread')),
        dx=as_number(data.get('dx')),
        dy=as_number(data.get('dy')),
        duration=duration,
        old_rect=old_rect,
        new_rect=new_rect,
        old_page_rect=rect_from_js(data.get('old_page_rect'), old_rect),
        new_page_rect=rect_from_js(data.get('new_page_rect'), new_rect),
    )


def flip_rect(page: QRectF, text: QRectF, spread: bool) -> QRectF:
    # The part of the screen that turns over in a page curl, the whole page,
    # including the header, footer and margins, so that they turn with the
    # page. A two page spread turns around the middle of the text area, so for
    # it the page is made symmetric about that, leaving out the excess of the
    # wider side margin, when the margins are unequal.
    if not spread:
        return QRectF(page)
    cx = text.center().x()
    half = max(text.width() / 2, min(cx - page.left(), page.right() - cx))
    return QRectF(cx - half, page.top(), 2 * half, page.height())


def page_piece(rect: QRectF, spread: bool, side: Literal['left', 'right'], forward_side: Literal['left', 'right']) -> Piece | None:
    if spread:
        # Two pages per screen, they turn around the spine in the middle
        cx = rect.center().x()
        if side == 'left':
            return Piece(QRectF(rect.left(), rect.top(), cx - rect.left(), rect.height()), cx, -1)
        return Piece(QRectF(cx, rect.top(), rect.right() - cx, rect.height()), cx, 1)
    # A single page per screen, it is hinged at the edge opposite the
    # direction of page progression, so only the forward side has a page
    if side != forward_side:
        return None
    if side == 'right':
        return Piece(rect, rect.left(), 1)
    return Piece(rect, rect.right(), -1)


def page_path(rect: QRectF) -> QPainterPath:
    ans = QPainterPath()
    ans.addRect(rect)
    return ans


def reflection(m: QPointF, n: QPointF) -> QTransform:
    # Reflection across the line through m with unit normal n
    nx, ny = n.x(), n.y()
    d = 2 * (m.x() * nx + m.y() * ny)
    return QTransform(1 - 2 * nx * nx, -2 * nx * ny, -2 * nx * ny, 1 - 2 * ny * ny, d * nx, d * ny)


def half_plane(m: QPointF, n: QPointF, size: float) -> QPainterPath:
    # The points p for which (p - m).n >= 0, as a polygon of the specified size
    along = QPointF(-n.y(), n.x()) * size
    away = n * size
    ans = QPainterPath()
    ans.addPolygon(QPolygonF([m + along, m + along + away, m - along + away, m - along]))
    ans.closeSubpath()
    return ans


class CurlGeometry(NamedTuple):
    fold: QPointF  # a point on the fold line
    normal: QPointF  # unit normal of the fold line, pointing towards the part of the page being folded over
    depth: float  # distance from the fold line to the corner being turned
    folded: QPainterPath  # the part of the page being folded over, in its original position
    flat: QPainterPath  # the part of the page that is still flat
    flap: QPainterPath  # the part of the page being folded over, after folding
    reflect: QTransform  # maps the original position of the folded part to its folded position


def curl_geometry(leaf: Piece, t: float) -> CurlGeometry | None:
    # The page is folded along a line so that its bottom outer corner lies at
    # a point that moves from its original position to its mirror image on
    # the other side of the hinge. The point lifts along an arc so that the
    # corner peels before the rest of the page.
    r = leaf.source
    w, h = r.width(), r.height()
    if w <= 0 or h <= 0:
        return None
    hinge, side, bottom = leaf.hinge, leaf.side, r.bottom()
    start = QPointF(hinge + side * w, bottom)
    corner = QPointF(hinge + side * w * (1 - 2 * t), bottom - 0.15 * h * math.sin(math.pi * t))
    # Paper does not stretch, so the corner cannot be further from the bottom
    # of the hinge than the width of the page
    anchor = QPointF(hinge, bottom)
    v = corner - anchor
    dist = math.hypot(v.x(), v.y())
    if dist > w:
        corner = anchor + v * (w / dist)
    diff = start - corner
    length = math.hypot(diff.x(), diff.y())
    if length < 0.5:
        return None
    n = diff / length
    m = (start + corner) / 2
    size = 4 * (w + h)
    page = page_path(r)
    folded = page.intersected(half_plane(m, n, size))
    flat = page.intersected(half_plane(m, QPointF(-n.x(), -n.y()), size))
    reflect = reflection(m, n)
    return CurlGeometry(m, n, length / 2, folded, flat, reflect.map(folded), reflect)


def as_texture(pixmap: QPixmap) -> tuple[QPixmap, float]:
    # A copy of pixmap with a device pixel ratio of 1, for use in a brush,
    # along with its original device pixel ratio
    dpr = pixmap.devicePixelRatio()
    ans = QPixmap(pixmap)
    ans.setDevicePixelRatio(1)
    return ans, dpr


def draw_region(p: QPainter, pixmap: QPixmap, source: QRectF, target: QRectF | None = None) -> None:
    # Draw the region source (in widget coordinates) of a screenshot
    dpr = pixmap.devicePixelRatio()
    src = QRectF(source.x() * dpr, source.y() * dpr, source.width() * dpr, source.height() * dpr)
    p.drawPixmap(source if target is None else target, pixmap, src)


class PageFlip(QWidget):
    # Covers the web view showing a screenshot of it while a page turn is in
    # progress, animating from the old page to the new page.

    def __init__(self, view: QWidget, parent: QWidget) -> None:
        super().__init__(parent)
        self.view = view
        self.before: QPixmap | None = None
        self.after: QPixmap | None = None
        self.params: TurnParams | None = None
        self.before_texture = self.after_texture = QPixmap()
        self.before_dpr = self.after_dpr = 1.0
        self.paper_color = QColor(Qt.GlobalColor.white)
        self.progress = 0.0
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.animation = QVariantAnimation(self)
        self.animation.setStartValue(0.0)
        self.animation.setEndValue(1.0)
        self.animation.setEasingCurve(QEasingCurve(QEasingCurve.Type.InOutSine))
        self.animation.valueChanged.connect(self.on_progress)
        self.animation.finished.connect(self.finish)
        self.safety_timer = QTimer(self)
        self.safety_timer.setSingleShot(True)
        self.safety_timer.setInterval(SAFETY_TIMEOUT)
        self.safety_timer.timeout.connect(self.finish)
        view.installEventFilter(self)
        self.render_widget: QWidget | None = None
        self.animation_started_at = 0.0
        self.grabbing = False
        self.hide()

    def eventFilter(self, a0: QObject | None, a1: QEvent | None) -> bool:
        if a1 is None:
            return False
        if a0 is self.view:
            if a1.type() in (QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Hide):
                # The screenshots no longer match the view
                self.finish()
        elif a0 is self.render_widget and a1.type() == QEvent.Type.Paint:
            # The web view has rendered a new frame
            # Paint events caused by grabbing the view are ignored, as
            # otherwise every grab would schedule another one
            if not self.grabbing and self.after is not None and (time.monotonic() - self.animation_started_at) * 1000 < FRAME_REFRESH_PERIOD:
                QTimer.singleShot(0, self.refresh_after)
        return False

    def watch_render_widget(self) -> None:
        # The widget that displays frames rendered by the web view, it changes
        # if the render process is restarted
        w = self.view.focusProxy()
        if w is not self.render_widget:
            # The previous widget is deleted when the render process restarts
            if self.render_widget is not None and not sip.isdeleted(self.render_widget):
                self.render_widget.removeEventFilter(self)
            self.render_widget = w
            if w is not None:
                w.installEventFilter(self)

    def grab_view(self) -> QPixmap:
        self.grabbing = True
        try:
            return self.view.grab()
        finally:
            self.grabbing = False

    def refresh_after(self) -> None:
        if self.after is not None:
            self.after = self.grab_view()
            self.after_texture, self.after_dpr = as_texture(self.after)
            self.update()

    @property
    def is_active(self) -> bool:
        return self.before is not None

    def snapshot(self) -> None:
        # Freeze the view showing the old page, before the page is turned
        self.finish()
        self.watch_render_widget()
        self.before = self.grab_view()
        self.setGeometry(self.view.geometry())
        self.show()
        self.raise_()
        self.safety_timer.start()

    def animate(self, data: object) -> None:
        # Animate to the new page, which the view is now showing
        if self.before is None:
            return
        self.safety_timer.stop()
        params = parse_turn_data(data, QRectF(self.rect()))
        if params is None:
            print('Ignoring invalid page turn animation parameters:', repr(data))
            self.finish()
            return
        self.params = params
        self.after = self.grab_view()
        self.before_texture, self.before_dpr = as_texture(self.before)
        self.after_texture, self.after_dpr = as_texture(self.after)
        self.paper_color = self.sample_paper_color(self.after, params.new_rect)
        self.progress = 0.0
        self.animation.setDuration(params.duration)
        self.animation_started_at = time.monotonic()
        self.animation.start()

    def sample_paper_color(self, pixmap: QPixmap, rect: QRectF) -> QColor:
        # The color of the page background, from the top left corner of the
        # text area, which is inside the page margins
        dpr = pixmap.devicePixelRatio()
        img = pixmap.toImage()
        x, y = int((rect.x() + 2) * dpr), int((rect.y() + 2) * dpr)
        if 0 <= x < img.width() and 0 <= y < img.height():
            return img.pixelColor(x, y)
        return QColor(Qt.GlobalColor.white)

    def finish(self) -> None:
        self.animation.stop()
        self.safety_timer.stop()
        self.before = self.after = self.params = None
        self.before_texture = self.after_texture = QPixmap()
        self.hide()

    def on_progress(self, val: object) -> None:
        self.progress = as_number(val)
        self.update()

    def paintEvent(self, a0: QPaintEvent | None) -> None:
        if self.before is None:
            return
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        if self.after is None or self.params is None:
            draw_region(p, self.before, QRectF(self.rect()))
        elif self.params.mode == 'slide':
            self.paint_slide(p, self.before, self.after, self.params)
        else:
            self.paint_flip(p, self.before, self.after, self.params)
        p.end()

    def paint_slide(self, p: QPainter, before: QPixmap, after: QPixmap, params: TurnParams) -> None:
        # Move the old and new pages by the distance scrolled, so that content
        # present in both moves seamlessly
        t = self.progress
        draw_region(p, after, QRectF(self.rect()))
        p.save()
        p.setClipRect(params.new_rect)
        draw_region(p, before, params.old_rect, params.old_rect.translated(-params.dx * t, -params.dy * t))
        draw_region(p, after, params.new_rect, params.new_rect.translated(params.dx * (1 - t), params.dy * (1 - t)))
        p.restore()

    def paint_flip(self, p: QPainter, before: QPixmap, after: QPixmap, params: TurnParams) -> None:
        forward_side: Literal['left', 'right'] = 'left' if params.rtl else 'right'
        back_side: Literal['left', 'right'] = 'right' if params.rtl else 'left'
        # A backward turn is a forward turn from the new page to the old page,
        # played in reverse, which is how pages turn backwards in a paper book
        spread = params.spread
        old_r = flip_rect(params.old_page_rect, params.old_rect, spread)
        new_r = flip_rect(params.new_page_rect, params.new_rect, spread)
        if params.forward:
            t, front, back, front_r, back_r = self.progress, before, after, old_r, new_r
        else:
            t, front, back, front_r, back_r = 1 - self.progress, after, before, new_r, old_r
        # The page on the forward side turns over, revealing the page under it
        # in the back image. Its reverse side is the page on the back side in
        # the back image, which lands on top of the page on the back side in the
        # front image.
        leaf = page_piece(front_r, spread, forward_side, forward_side)
        static = page_piece(front_r, spread, back_side, forward_side)
        reverse = page_piece(back_r, spread, back_side, forward_side)
        draw_region(p, back, QRectF(self.rect()))
        if static is not None:
            draw_region(p, front, static.source)
        if leaf is not None:
            self.draw_curl(p, t, front is before, leaf, reverse)

    def texture(self, of_before: bool, transform: QTransform | None = None) -> QBrush:
        # A brush that paints the before or after screenshot in widget
        # coordinates, so that arbitrary paths can be filled with antialiasing
        pixmap, dpr = (self.before_texture, self.before_dpr) if of_before else (self.after_texture, self.after_dpr)
        ans = QBrush(pixmap)
        t = QTransform.fromScale(1 / dpr, 1 / dpr)
        if transform is not None:
            t = t * transform
        ans.setTransform(t)
        return ans

    def draw_curl(self, p: QPainter, t: float, front_is_before: bool, leaf: Piece, reverse: Piece | None) -> None:
        g = curl_geometry(leaf, t)
        if g is None:
            p.fillPath(page_path(leaf.source), self.texture(front_is_before))
            return
        n, m = g.normal, g.fold
        width = leaf.source.width()
        # Shadows and shading fade out as the page approaches lying flat at
        # either end of the turn, so that they do not vanish abruptly when
        # the animation ends (or appear abruptly when a backward turn starts)
        curl = max(0.0, min(1.0, 3 * math.sin(math.pi * t)))

        def shade(alpha: int, white: bool = False) -> QColor:
            v = 255 if white else 0
            return QColor(v, v, v, round(alpha * curl))

        # Shadow cast by the curling page onto the page being uncovered
        shadow_length = max(1, min(g.depth, 0.04 * width + 25))
        grad = QLinearGradient(m, m + n * shadow_length)
        grad.setColorAt(0, shade(90))
        grad.setColorAt(1, QColor(0, 0, 0, 0))
        p.fillPath(g.folded, QBrush(grad))

        # The part of the page that is still flat
        p.fillPath(g.flat, self.texture(front_is_before))

        # Soft shadow around the edges of the curling part
        for pen_width, alpha in ((16, 14), (9, 18), (4, 26)):
            pen = QPen(shade(alpha), pen_width)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.strokePath(g.flap, pen)

        # The reverse side of the curling part
        if reverse is not None:
            # The page that will be lying on the back side once the turn completes
            mirror = QTransform(-1, 0, 0, 1, 2 * leaf.hinge, 0)
            p.fillPath(g.flap, self.texture(not front_is_before, mirror * g.reflect))
        else:
            # The back of the paper, with the text faintly showing through
            p.fillPath(g.flap, self.texture(front_is_before, g.reflect))
            paper = QColor(self.paper_color)
            paper.setAlpha(220)
            p.fillPath(g.flap, paper)

        # Shading that makes the paper look curved near the fold
        grad = QLinearGradient(m, m - n * max(1, g.depth))
        grad.setColorAt(0, shade(80))
        grad.setColorAt(0.05, shade(30))
        grad.setColorAt(0.16, shade(50, white=True))
        grad.setColorAt(0.35, QColor(255, 255, 255, 0))
        grad.setColorAt(1, shade(30))
        p.fillPath(g.flap, QBrush(grad))


def find_tests() -> TestSuite:
    import unittest

    class PageFlipTest(unittest.TestCase):
        def test_parse_turn_data(self) -> None:
            full = QRectF(0, 0, 1000, 800)
            self.assertIsNone(parse_turn_data(None, full))
            self.assertIsNone(parse_turn_data({'mode': 'curl'}, full))
            p = parse_turn_data({'mode': 'flip', 'duration': 1e9, 'old_rect': [10, 20, 30], 'new_rect': [1, 2, 3, 4]}, full)
            assert p is not None
            self.assertEqual(p.duration, 5000)
            self.assertEqual(p.old_rect, full)
            self.assertEqual(p.new_rect, QRectF(1, 2, 3, 4))
            # Missing or invalid page rects fall back to the text area
            self.assertEqual(p.old_page_rect, p.old_rect)
            self.assertEqual(p.new_page_rect, p.new_rect)
            p = parse_turn_data({'mode': 'slide', 'new_rect': [1, 2, 3, 4], 'new_page_rect': [0, 0, float('nan'), 9]}, full)
            assert p is not None
            self.assertEqual(p.new_page_rect, QRectF(1, 2, 3, 4))
            p = parse_turn_data({'mode': 'flip', 'new_page_rect': [0, 0, 5, 9]}, full)
            assert p is not None
            self.assertEqual((p.new_rect, p.new_page_rect), (full, QRectF(0, 0, 5, 9)))

        def test_flip_rect(self) -> None:
            page = QRectF(0, 0, 1000, 800)
            text = QRectF(20, 50, 880, 700)  # left margin 20, right margin 100
            # A single page turns as a whole
            self.assertEqual(flip_rect(page, text, False), page)
            # A spread is symmetric about the middle of the text area, using
            # the narrower margin
            self.assertEqual(flip_rect(page, text, True), QRectF(0, 0, 920, 800))
            # It never cuts into the text area
            self.assertEqual(flip_rect(text, text, True), text)

    return unittest.defaultTestLoader.loadTestsFromTestCase(PageFlipTest)
