#!/usr/bin/env python
# License: GPL v3 Copyright: 2020, Kovid Goyal <kovid at kovidgoyal.net>

import json
import math
from collections import defaultdict
from functools import lru_cache
from itertools import chain
from typing import TYPE_CHECKING

from qt.core import (
    QAbstractItemView,
    QColor,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFont,
    QHBoxLayout,
    QIcon,
    QImage,
    QItemSelectionModel,
    QKeySequence,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPainter,
    QPainterPath,
    QPalette,
    QPixmap,
    QPushButton,
    QRect,
    QSize,
    QSizePolicy,
    QStyle,
    Qt,
    QTextCursor,
    QTextEdit,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

from calibre.constants import builtin_colors_dark, builtin_colors_light, builtin_decorations
from calibre.ebooks.epub.cfi.parse import cfi_sort_key
from calibre.gui2 import error_dialog, is_dark_theme, safe_open_url
from calibre.gui2.dialogs.confirm_delete import confirm
from calibre.gui2.gestures import GestureManager
from calibre.gui2.library.annotations import ChapterGroup, Details, render_notes, render_timestamp
from calibre.gui2.library.annotations import Export as ExportBase
from calibre.gui2.viewer import get_boss, link_prefix_for_location_links
from calibre.gui2.viewer.config import get_session_pref, vprefs
from calibre.gui2.viewer.search import SearchInput, match_spans
from calibre.gui2.viewer.shortcuts import get_shortcut_for
from calibre.gui2.widgets2 import Dialog
from calibre.utils.localization import _, ngettext
from calibre_extensions.progress_indicator import set_no_activate_on_click

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping

    from qt.core import QEvent, QKeyEvent, QPoint, QUrl

    from calibre.ebooks.epub.cfi.parse import CFISortKey
    from calibre.gui2.viewer.search import Search

    StyleKey = tuple[tuple[str, object], ...]

decoration_cache: dict[tuple[bool, int, float, StyleKey, bool], QColor | QPixmap | None] = {}
highlight_role = Qt.ItemDataRole.UserRole
section_role = highlight_role + 1


@lru_cache(maxsize=8)
def wavy_path(width: int, height: int, y_origin: int) -> QPainterPath:
    half_height = height / 2
    path = QPainterPath()
    pi2 = math.pi * 2
    num = 100
    num_waves = 4
    wav_limit = num // num_waves
    sin = math.sin
    path.reserve(num)
    for i in range(num):
        x = width * i / num
        rads = pi2 * (i % wav_limit) / wav_limit
        factor = sin(rads)
        y = y_origin + factor * half_height
        path.lineTo(x, y) if i else path.moveTo(x, y)
    return path


def compute_style_key(style: Mapping[str, object]) -> StyleKey:
    return tuple((k, style[k]) for k in sorted(style))


def custom_highlight_styles() -> dict[str, dict]:
    c = get_session_pref('custom_highlight_styles', [], '')
    ans = {}
    for s in c:
        s = s.copy()
        s['type'] = 'custom'
        ans[f'custom-{s["friendly_name"]}'] = s
    return ans


@lru_cache(2)
def builtin_highlight_styles() -> dict[str, dict[str, object]]:
    ans: dict[str, dict[str, object]] = {}
    for which in builtin_colors_light:
        ans[f'color-{which}'] = {'kind': 'color', 'which': which, 'type': 'builtin'}
    for which in builtin_decorations:
        ans[f'decoration-{which}'] = {'kind': 'decoration', 'which': which, 'type': 'builtin'}
    return ans


class HighlightColorCombo(QComboBox):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        is_dark = is_dark_theme()
        sz = self.iconSize().width()
        dpr = self.devicePixelRatioF()
        self.default_style_name = ''
        for name, style in custom_highlight_styles().items():
            self.addItem(QIcon(decoration_for_style(self.palette(), style, sz, dpr, is_dark, as_pixmap_only=True)), '', name)
        for name, style in builtin_highlight_styles().items():
            self.default_style_name = self.default_style_name or name
            self.addItem(QIcon(decoration_for_style(self.palette(), style, sz, dpr, is_dark, as_pixmap_only=True)), '', name)
        self.setCurrentIndex(self.findData(self.default_style_name))

    @property
    def highlight_style_name(self) -> str:
        return self.currentData()

    @highlight_style_name.setter
    def highlight_style_name(self, val: str) -> None:
        idx = self.findData(val)
        if idx > -1:
            self.setCurrentIndex(idx)


def style_definition_for_name(name: str) -> dict[str, object]:
    bs = builtin_highlight_styles()
    if ans := bs.get(name):
        return ans
    if ans := custom_highlight_styles().get(name):
        return ans
    return next(iter(bs.values()))


def decoration_for_style(
    palette: QPalette, style: dict, icon_size: int, device_pixel_ratio: float, is_dark: bool, as_pixmap_only: bool = False
) -> QColor | QPixmap | None:
    style_key = (is_dark, icon_size, device_pixel_ratio, compute_style_key(style), as_pixmap_only)
    if style_key in decoration_cache:
        return decoration_cache[style_key]
    ans: QColor | QPixmap | None = None
    kind = style.get('kind')
    if kind == 'color':
        key = 'dark' if is_dark else 'light'
        val = style.get(key)
        if val is None:
            which = style.get('which')
            val = (builtin_colors_dark if is_dark else builtin_colors_light).get(which)
        if val is None:
            val = style.get('background-color')
        if val is not None:
            ans = QColor(val)
    elif kind == 'decoration':
        which = style.get('which')
        if which is not None:
            q = builtin_decorations.get(which)
            if q is not None:
                style = q
        sz = math.ceil(icon_size * device_pixel_ratio)
        canvas = QImage(sz, sz, QImage.Format.Format_ARGB32)
        canvas.fill(Qt.GlobalColor.transparent)
        canvas.setDevicePixelRatio(device_pixel_ratio)
        p = QPainter(canvas)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(palette.color(QPalette.ColorRole.WindowText))
        irect = QRect(0, 0, icon_size, icon_size)
        adjust = -2
        text_rect = p.drawText(irect.adjusted(0, adjust, 0, adjust), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, 'a')
        p.drawRect(irect)
        fm = p.fontMetrics()
        pen = p.pen()
        if 'text-decoration-color' in style:
            pen.setColor(QColor(style['text-decoration-color']))
        lstyle = style.get('text-decoration-style') or 'solid'
        q = {
            'dotted': Qt.PenStyle.DotLine,
            'dashed': Qt.PenStyle.DashLine,
        }.get(lstyle)
        if q is not None:
            pen.setStyle(q)
        lw = fm.lineWidth()
        if lstyle == 'double':
            lw * 2
        pen.setWidth(fm.lineWidth())
        q = style.get('text-decoration-line') or 'underline'
        assert text_rect is not None
        pos = text_rect.bottom()
        height = irect.bottom() - pos
        if q == 'overline':
            pos = height
        elif q == 'line-through':
            pos = text_rect.center().y() - adjust - lw // 2
        p.setPen(pen)
        if lstyle == 'wavy':
            p.drawPath(wavy_path(icon_size, height, pos))
        else:
            p.drawLine(0, pos, irect.right(), pos)
        p.end()
        ans = QPixmap.fromImage(canvas)
    elif 'background-color' in style:
        ans = QColor(style['background-color'])
    if as_pixmap_only and isinstance(ans, QColor):
        sz = math.ceil(icon_size * device_pixel_ratio)
        canvas = QImage(sz, sz, QImage.Format.Format_ARGB32)
        canvas.fill(ans)
        canvas.setDevicePixelRatio(device_pixel_ratio)
        ans = QPixmap.fromImage(canvas)
    decoration_cache[style_key] = ans
    return ans


class SwatchList(QListWidget):
    def __init__(self, all_styles: Iterable[dict], selected_styles: Collection[StyleKey], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setViewMode(QListView.ViewMode.IconMode)
        assert parent is not None
        parent_style = parent.style()
        assert parent_style is not None
        icon_size = parent_style.pixelMetric(QStyle.PixelMetric.PM_IconViewIconSize, None, self)
        self.setIconSize(QSize(icon_size, icon_size))
        self.setSpacing(20)
        dpr = self.devicePixelRatioF()
        is_dark = is_dark_theme()
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemNeverHasChildren
        self.itemClicked.connect(self.toggle_item)
        for s in all_styles:
            key = compute_style_key(s)
            dec = decoration_for_style(self.palette(), s, icon_size, dpr, is_dark)
            i = QListWidgetItem(self)
            i.setFlags(flags)
            i.setData(Qt.ItemDataRole.UserRole, s)
            i.setData(Qt.ItemDataRole.UserRole + 1, key)
            if dec:
                i.setData(Qt.ItemDataRole.DecorationRole, dec)
            i.setCheckState(Qt.CheckState.Checked if selected_styles and key in selected_styles else Qt.CheckState.Unchecked)

    def toggle_item(self, item: QListWidgetItem) -> None:
        item.setCheckState(Qt.CheckState.Unchecked if item.checkState() == Qt.CheckState.Checked else Qt.CheckState.Checked)

    @property
    def selected_styles(self) -> Iterator[StyleKey]:
        for i in range(self.count()):
            item = self.item(i)
            assert item is not None
            if item.checkState() == Qt.CheckState.Checked:
                yield item.data(Qt.ItemDataRole.UserRole + 1)

    def select_all(self) -> None:
        for i in range(self.count()):
            item = self.item(i)
            assert item is not None
            item.setCheckState(Qt.CheckState.Checked)

    def select_none(self) -> None:
        for i in range(self.count()):
            item = self.item(i)
            assert item is not None
            item.setCheckState(Qt.CheckState.Unchecked)


class FilterDialog(Dialog):
    def __init__(self, all_styles: Iterable[dict], show_only_styles: Collection[StyleKey], parent: QWidget | None = None) -> None:
        self.all_styles, self.show_only_styles = all_styles, show_only_styles
        super().__init__(_('Filter shown highlights'), 'filter-highlights', parent=parent)

    def sizeHint(self) -> QSize:
        return QSize(500, 400)

    def setup_ui(self) -> None:
        self.setWindowIcon(QIcon.ic('filter.png'))
        self.l = l = QVBoxLayout(self)
        la = QLabel(_('Choose what kinds of highlights will be displayed, below. If none are selected, no filtering is performed.'))
        la.setWordWrap(True)
        l.addWidget(la)
        self.swatches = s = SwatchList(self.all_styles, self.show_only_styles, self)
        l.addWidget(s)
        l.addWidget(self.bb)
        btn_all = self.bb.addButton(_('Select &all'), QDialogButtonBox.ButtonRole.ActionRole)
        assert btn_all is not None
        btn_all.clicked.connect(s.select_all)
        btn_none = self.bb.addButton(_('Select &none'), QDialogButtonBox.ButtonRole.ActionRole)
        assert btn_none is not None
        btn_none.clicked.connect(s.select_none)

    @property
    def selected_styles(self) -> frozenset[StyleKey]:
        return frozenset(self.swatches.selected_styles)


class Export(ExportBase):
    prefs = vprefs
    pref_name = 'highlight_export_format'

    def file_type_data(self) -> tuple[str, str]:
        return _('calibre highlights'), 'calibre_highlights'

    def initial_filename(self) -> str:
        return _('highlights')

    def exported_data(self) -> str:
        fmt = self.export_format.currentData()
        link_prefix = link_prefix_for_location_links()

        def _generate_markdown() -> str:
            lines: list[str] = []
            root = ChapterGroup()
            for a in self.annotations:
                root.add_annot(a)
            root.render_as_text(lines, True, link_prefix)
            return '\n'.join(lines).strip()

        if fmt == 'calibre_highlights':
            return json.dumps(
                {
                    'version': 1,
                    'type': 'calibre_highlights',
                    'highlights': self.annotations,
                },
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )

        if fmt == 'html':
            root = ChapterGroup()
            for a in self.annotations:
                root.add_annot(a)
            return root.render_as_html(link_prefix)

        if fmt == 'md':
            return _generate_markdown()

        # plain text
        lines: list[str] = []
        root = ChapterGroup()
        for a in self.annotations:
            root.add_annot(a)
        root.render_as_text(lines, False, link_prefix)
        return '\n'.join(lines).strip()


class ChangeStyleDialog(Dialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        Dialog.__init__(self, name='change-style-highlights', title=_('Change highlight style'), parent=parent)

    def sizeHint(self) -> QSize:
        return QSize(300, 120)

    def setup_ui(self) -> None:
        self.setWindowIcon(QIcon.ic('format-text-color.png'))
        l = QVBoxLayout(self)
        la = QLabel(_('Choose new highlight style:'))
        l.addWidget(la)
        self.style_combo = HighlightColorCombo(self)
        l.addWidget(self.style_combo)
        l.addWidget(self.bb)

    @property
    def style_name(self) -> str:
        return self.style_combo.highlight_style_name


class Highlights(QTreeWidget):
    jump_to_highlight = pyqtSignal(object)
    current_highlight_changed = pyqtSignal(object)
    delete_requested = pyqtSignal()
    delete_key_pressed = pyqtSignal()
    edit_requested = pyqtSignal()
    edit_notes_requested = pyqtSignal()
    export_selected_requested = pyqtSignal()
    change_style_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        QTreeWidget.__init__(self, parent)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.show_context_menu)
        self.styles_to_show: Collection[StyleKey] = frozenset()
        self.default_decoration = QIcon.ic('blank.png')
        self.setHeaderHidden(True)
        self.num_of_items = 0
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        set_no_activate_on_click(self)
        self.itemActivated.connect(self.item_activated)
        self.currentItemChanged.connect(self.current_item_changed)
        self.uuid_map: dict[str, tuple[int, int]] = {}
        self.unanchored_uuids: frozenset[str] = frozenset()
        self.section_font = QFont(self.font())
        self.section_font.setItalic(True)
        self.gesture_manager = GestureManager(self)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)

    def viewportEvent(self, event: QEvent | None) -> bool:
        if hasattr(self, 'gesture_manager'):
            ret = self.gesture_manager.handle_event(event)
            if ret is not None:
                return ret
        return super().viewportEvent(event)

    def show_context_menu(self, point: QPoint) -> bool:
        index = self.indexAt(point)
        h = index.data(highlight_role)
        selected = list(self.selected_highlights)
        n = len(selected)
        self.context_menu = m = QMenu(self)
        if h is not None or n:
            if n <= 1:
                m.addAction(QIcon.ic('edit_input.png'), _('Modify this highlight'), self.edit_requested.emit)
                m.addAction(QIcon.ic('modified.png'), _('Edit notes for this highlight'), self.edit_notes_requested.emit)
            m.addAction(
                QIcon.ic('format-text-color.png'),
                ngettext('Change style of this highlight', 'Change style of {} highlights', n).format(n),
                self.change_style_requested.emit,
            )
            m.addAction(
                QIcon.ic('trash.png'),
                ngettext('Delete this highlight', 'Delete selected highlights', n),
                self.delete_requested.emit,
            )
        m.addSeparator()
        if n:
            m.addAction(QIcon.ic('save.png'), _('Export selected highlights'), self.export_selected_requested.emit)
        m.addAction(QIcon.ic('edit-select-all.png'), _('Select all highlights'), self.selectAll)
        m.addAction(QIcon.ic('plus.png'), _('Expand all'), self.expandAll)
        m.addAction(QIcon.ic('minus.png'), _('Collapse all'), self.collapseAll)
        self.context_menu.popup(self.mapToGlobal(point))
        return True

    def current_item_changed(self, current: QTreeWidgetItem | None, previous: QTreeWidgetItem | None) -> None:
        self.current_highlight_changed.emit(current.data(0, highlight_role) if current is not None else None)

    def load(self, highlights: Iterable[dict], preserve_state: bool = False) -> None:
        s = self.style()
        assert s is not None
        expanded_chapters = set()
        if preserve_state:
            root = self.invisibleRootItem()
            assert root is not None
            for i in range(root.childCount()):
                chapter = root.child(i)
                assert chapter is not None
                if chapter.isExpanded():
                    expanded_chapters.add(chapter.data(0, section_role))
        icon_size = s.pixelMetric(QStyle.PixelMetric.PM_SmallIconSize, None, self)
        dpr = self.devicePixelRatioF()
        is_dark = is_dark_theme()
        self.clear()
        self.uuid_map = {}
        highlights = (h for h in highlights if not h.get('removed') and h.get('highlighted_text'))
        smap = {}
        repeated_short_titles = defaultdict(set)

        @lru_cache
        def tooltip_for(tfam: tuple[str, ...]) -> str:
            tooltip = ''
            if len(tfam) > 1:
                lines = []
                for i, node in enumerate(tfam):
                    lines.append('\xa0\xa0' * i + '➤ ' + node)
                tooltip = ngettext('Table of Contents section:', 'Table of Contents sections:', len(lines))
                tooltip += '\n' + '\n'.join(lines)
            return tooltip

        for h in self.sorted_highlights(highlights):
            tfam = tuple(h.get('toc_family_titles') or ())
            spine_index = h.get('spine_index', -1)
            if tfam:
                tsec = tfam[0]
                lsec = tfam[-1]
                key = (spine_index,) + tfam
            else:
                tsec = h.get('top_level_section_title')
                lsec = h.get('lowest_level_section_title')
                key = (spine_index, tsec or '', lsec or '')
            short_title = lsec or tsec or _('Unknown')
            section = {
                'title': short_title,
                'tfam': tfam,
                'tsec': tsec,
                'lsec': lsec,
                'items': [],
                'tooltip': tooltip_for(tfam),
                'key': key,
            }
            smap.setdefault(key, section)['items'].append(h)
            repeated_short_titles[short_title].add(key)

        for keys in repeated_short_titles.values():
            if len(keys) > 1:
                for key in keys:
                    section = smap[key]
                    if section['tfam']:
                        section['title'] = ' ➤ '.join(section['tfam'])
                    elif section['tsec'] and section['lsec']:
                        section['title'] = ' ➤ '.join((section['tsec'], section['lsec']))

        for secnum, (sec_key, sec) in enumerate(smap.items()):
            section = QTreeWidgetItem([sec['title']], 1)
            section.setFlags(Qt.ItemFlag.ItemIsEnabled)
            section.setFont(0, self.section_font)
            section.setData(0, section_role, sec['key'])
            if sec['tooltip']:
                section.setToolTip(0, sec['tooltip'])
            self.addTopLevelItem(section)
            section.setExpanded(not preserve_state or sec['key'] in expanded_chapters)
            for itemnum, h in enumerate(sec['items']):
                item = QTreeWidgetItem(section, [self.text_for_highlight(h)], 2)
                item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemNeverHasChildren)
                item.setData(0, highlight_role, h)
                try:
                    dec = decoration_for_style(self.palette(), h.get('style') or {}, icon_size, dpr, is_dark)
                except Exception:
                    import traceback

                    traceback.print_exc()
                    dec = None
                if dec is None:
                    dec = self.default_decoration
                item.setData(0, Qt.ItemDataRole.DecorationRole, dec)
                item.setData(0, Qt.ItemDataRole.ToolTipRole, self.tooltip_for_highlight(h))
                self.uuid_map[h['uuid']] = secnum, itemnum
                self.num_of_items += 1
        self.apply_filters()

    def text_for_highlight(self, h: dict) -> str:
        txt: str = h.get('highlighted_text') or ''
        txt = txt.replace('\n', ' ')
        if h.get('notes'):
            txt = '•' + txt
        if len(txt) > 100:
            txt = txt[:100] + '…'
        if h.get('uuid') in self.unanchored_uuids:
            txt = '⚠ ' + txt
        return txt

    def tooltip_for_highlight(self, h: dict) -> str | None:
        parts = []
        if h.get('uuid') in self.unanchored_uuids:
            parts.append(_('The highlighted text was not found in the book, it may have been changed by editing the book'))
        if ts := h.get('timestamp'):
            parts.append(render_timestamp(ts))
        return '\n\n'.join(parts) or None

    def set_unanchored(self, uuids: Iterable[str]) -> None:
        uuids = frozenset(uuids)
        if uuids == self.unanchored_uuids:
            return
        changed = uuids ^ self.unanchored_uuids
        self.unanchored_uuids = uuids
        for item in self.iteritems():
            h = item.data(0, highlight_role)
            if h['uuid'] in changed:
                item.setText(0, self.text_for_highlight(h))
                item.setData(0, Qt.ItemDataRole.ToolTipRole, self.tooltip_for_highlight(h))

    def sorted_highlights(self, highlights: Iterable[dict]) -> list[dict]:
        def_idx = 999999999999999
        defval = def_idx, cfi_sort_key('/99999999')

        def cfi_key(h: dict) -> tuple[int, CFISortKey]:
            cfi = h.get('start_cfi')
            si = h.get('spine_index', def_idx)
            return (si, cfi_sort_key(cfi)) if cfi else defval

        return sorted(highlights, key=cfi_key)

    def refresh(self, highlights: Iterable[dict]) -> None:
        h = self.current_highlight
        neighbors = []
        if h is not None:
            # Only consider neighbors in expanded sections as selecting an
            # item in a collapsed section would expand it
            ids = [
                item.data(0, highlight_role)['uuid']
                for item in self.iteritems()
                if not item.isHidden() and ((parent := item.parent()) is None or parent.isExpanded() or item is self.currentItem())
            ]
            if h['uuid'] in ids:
                i = ids.index(h['uuid'])
                neighbors = ids[i + 1 :] + ids[:i][::-1]
        self.load(highlights, preserve_state=True)
        if h is not None:
            for uuid in chain((h['uuid'],), neighbors):
                if self.find_annot_id(uuid):
                    if uuid != h['uuid'] and (item := self.currentItem()) is not None:
                        self.scrollToItem(item)
                    break

    def iteritems(self) -> Iterator[QTreeWidgetItem]:
        root = self.invisibleRootItem()
        assert root is not None
        for i in range(root.childCount()):
            sec = root.child(i)
            assert sec is not None
            for k in range(sec.childCount()):
                child = sec.child(k)
                assert child is not None
                yield child

    def count(self) -> int:
        return self.num_of_items

    def find_query(self, query: Search) -> bool:
        items = tuple(self.iteritems())
        count = len(items)
        cr = -1
        ch = self.current_highlight
        if ch:
            q = ch['uuid']
            for i, item in enumerate(items):
                h = item.data(0, highlight_role)
                if h['uuid'] == q:
                    cr = i
        if query.backwards:
            if cr < 0:
                cr = count
            indices = chain(range(cr - 1, -1, -1), range(count - 1, cr - 1, -1))
        else:
            if cr < 0:
                cr = -1
            indices = chain(range(cr + 1, count), range(cr + 1))
        for i in indices:
            h = items[i].data(0, highlight_role)
            if any(next(match_spans(text, query), None) is not None for text in (h['highlighted_text'], h.get('notes') or '')):
                self.set_current_row(*self.uuid_map[h['uuid']])
                return True
        return False

    def find_annot_id(self, annot_id: str) -> bool:
        q = self.uuid_map.get(annot_id)
        if q is not None:
            self.set_current_row(*q)
            return True
        return False

    def set_current_row(self, sec_idx: int, item_idx: int) -> bool:
        sec = self.topLevelItem(sec_idx)
        if sec is not None:
            item = sec.child(item_idx)
            if item is not None:
                self.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.ClearAndSelect)
                return True
        return False

    def item_activated(self, item: QTreeWidgetItem) -> None:
        h = item.data(0, highlight_role)
        if h is not None:
            self.jump_to_highlight.emit(h)

    @property
    def current_highlight(self) -> dict | None:
        i = self.currentItem()
        if i is not None:
            return i.data(0, highlight_role)

    @property
    def all_highlights(self) -> Iterator[dict]:
        for item in self.iteritems():
            yield item.data(0, highlight_role)

    @property
    def selected_highlights(self) -> Iterator[dict]:
        for item in self.selectedItems():
            yield item.data(0, highlight_role)

    @property
    def all_highlight_styles(self) -> Iterator[dict]:
        seen = set()
        for h in self.all_highlights:
            s = h.get('style')
            if h.get('removed') or h.get('type') != 'highlight' or not s:
                continue
            k = compute_style_key(s)
            if k not in seen:
                yield s
                seen.add(k)

    def apply_filters(self) -> None:
        q = self.styles_to_show
        for item in self.iteritems():
            h = item.data(0, highlight_role)
            hidden = False
            if q:
                skey = compute_style_key(h.get('style', {}))
                hidden = skey not in q
            item.setHidden(hidden)
        root = self.invisibleRootItem()
        assert root is not None
        for i in range(root.childCount()):
            sec = root.child(i)
            assert sec is not None
            for k in range(sec.childCount()):
                child_k = sec.child(k)
                assert child_k is not None
                if not child_k.isHidden():
                    sec.setHidden(False)
                    break
            else:
                sec.setHidden(True)

    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        assert event is not None
        if event.matches(QKeySequence.StandardKey.Delete):
            self.delete_key_pressed.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_F2:
            self.edit_requested.emit()
            event.accept()
            return
        return super().keyPressEvent(event)


class NotesEditDialog(Dialog):
    def __init__(self, notes: str, parent: QWidget | None = None) -> None:
        self.initial_notes = notes
        Dialog.__init__(self, name='edit-notes-highlight', title=_('Edit notes'), parent=parent)

    def setup_ui(self) -> None:
        l = QVBoxLayout(self)
        self.qte = qte = QTextEdit(self)
        qte.setMinimumHeight(400)
        qte.setMinimumWidth(600)
        if self.initial_notes:
            qte.setPlainText(self.initial_notes)
            qte.moveCursor(QTextCursor.MoveOperation.End)
        l.addWidget(qte)
        l.addWidget(self.bb)

    @property
    def notes(self) -> str:
        return self.qte.toPlainText().rstrip()


class NotesDisplay(Details):
    notes_edited = pyqtSignal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        Details.__init__(self, parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.anchorClicked.connect(self.anchor_clicked)
        self.current_notes = ''

    def show_notes(self, text: str = '') -> None:
        text = (text or '').strip()
        self.setVisible(bool(text))
        self.current_notes = text
        html = '\n'.join(render_notes(text))
        self.setHtml('<div><a href="edit://moo">{}</a></div>{}'.format(_('Edit notes'), html))
        doc = self.document()
        assert doc is not None
        doc.setDefaultStyleSheet('a[href] { text-decoration: none }')
        h = doc.size().height() + 2
        self.setMaximumHeight(int(h))

    def anchor_clicked(self, qurl: QUrl) -> None:
        if qurl.scheme() == 'edit':
            self.edit_notes()
        else:
            safe_open_url(qurl)

    def edit_notes(self) -> None:
        current_text = self.current_notes
        d = NotesEditDialog(current_text, self)
        if d.exec() == QDialog.DialogCode.Accepted and d.notes != current_text:
            self.notes_edited.emit(d.notes)


class HighlightsPanel(QWidget):
    request_highlight_action = pyqtSignal(object, object)
    web_action = pyqtSignal(object, object)
    toggle_requested = pyqtSignal()
    notes_edited_signal = pyqtSignal(object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        QWidget.__init__(self, parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.l = l = QVBoxLayout(self)
        l.setContentsMargins(0, 0, 0, 0)
        self.search_input = si = SearchInput(self, 'highlights-search', show_return_button=False)
        si.do_search.connect(self.search_requested)
        l.addWidget(si)

        h = QHBoxLayout()
        la = QLabel(_('Double click to jump to an entry'))
        self.filter_button = b = QToolButton(self)
        b.setIcon(QIcon.ic('filter.png')), b.setToolTip(_('Show only highlights of specific types'))
        b.setAccessibleName(b.toolTip())
        b.clicked.connect(self.change_active_filter)
        h.addWidget(la), h.addStretch(10), h.addWidget(b)
        l.addLayout(h)

        self.highlights = h = Highlights(self)
        l.addWidget(h)
        h.jump_to_highlight.connect(self.jump_to_highlight)
        h.delete_requested.connect(self.remove_highlight)
        h.delete_key_pressed.connect(self.remove_highlight_from_keyboard)
        h.edit_requested.connect(self.edit_highlight)
        h.edit_notes_requested.connect(self.edit_notes)
        h.current_highlight_changed.connect(self.current_highlight_changed)
        h.export_selected_requested.connect(self.export_selected)
        h.change_style_requested.connect(self.change_style_of_selected)
        self.load = h.load
        self.refresh = h.refresh
        self.set_unanchored = h.set_unanchored

        self.h = h = QHBoxLayout()

        def button(icon: str, text: str, tt: str, target: Callable[[], object]) -> QPushButton:
            b = QPushButton(QIcon.ic(icon), text, self)
            b.setToolTip(tt)
            b.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            b.clicked.connect(target)
            return b

        self.edit_button = button('edit_input.png', _('Modify'), _('Modify the selected highlight'), self.edit_highlight)
        self.remove_button = button('trash.png', _('Delete'), _('Delete the selected highlights'), self.remove_highlight)
        self.export_button = button('save.png', _('Export'), _('Export all highlights'), self.export)
        h.addWidget(self.edit_button), h.addWidget(self.remove_button), h.addWidget(self.export_button)

        self.notes_display = nd = NotesDisplay(self)
        nd.notes_edited.connect(self.notes_edited)
        l.addWidget(nd)
        nd.setVisible(False)
        l.addLayout(h)

    def change_active_filter(self) -> None:
        d = FilterDialog(self.highlights.all_highlight_styles, self.highlights.styles_to_show, self)
        if d.exec() == QDialog.DialogCode.Accepted:
            self.highlights.styles_to_show = d.selected_styles
            self.highlights.apply_filters()

    def notes_edited(self, text: str) -> None:
        h = self.highlights.current_highlight
        if h is not None:
            h['notes'] = text
            self.web_action.emit('set-notes-in-highlight', h)
            self.notes_edited_signal.emit(h['uuid'], text)

    def set_tooltips(self, rmap: dict[str, list[str]]) -> None:
        pass

    def search_requested(self, query: Search) -> None:
        if not self.highlights.find_query(query):
            error_dialog(self, _('No matches'), _('No highlights match the search: {}').format(query.text), show=True)

    def focus(self) -> None:
        self.highlights.setFocus(Qt.FocusReason.OtherFocusReason)

    def jump_to_highlight(self, highlight: dict) -> None:
        boss = get_boss()
        if boss.check_for_read_aloud(_('the location of this highlight')):
            return
        self.request_highlight_action.emit(highlight['uuid'], 'goto')

    def current_highlight_changed(self, highlight: dict | None) -> None:
        nd = self.notes_display
        if highlight is None or not highlight.get('notes'):
            nd.show_notes()
        else:
            nd.show_notes(highlight['notes'])

    def no_selected_highlight(self) -> None:
        error_dialog(self, _('No selected highlight'), _('No highlight is currently selected'), show=True)

    def edit_highlight(self) -> None:
        boss = get_boss()
        if boss.check_for_read_aloud(_('the location of this highlight')):
            return
        h = self.highlights.current_highlight
        if h is None:
            return self.no_selected_highlight()
        self.request_highlight_action.emit(h['uuid'], 'edit')

    def edit_notes(self) -> None:
        self.notes_display.edit_notes()

    def remove_highlight(self) -> None:
        # The button does not take focus on mouse clicks, so it has focus only
        # when activated from the keyboard
        self.do_remove_highlight(self.remove_button if self.remove_button.hasFocus() else None)

    def remove_highlight_from_keyboard(self) -> None:
        self.do_remove_highlight(self.highlights)

    def do_remove_highlight(self, keep_focus_on: QWidget | None) -> None:
        highlights = tuple(self.highlights.selected_highlights)
        if not highlights:
            return self.no_selected_highlight()
        if confirm(
            ngettext(
                'Are you sure you want to delete this highlight permanently?',
                'Are you sure you want to delete all {} highlights permanently?',
                len(highlights),
            ).format(len(highlights)),
            'delete-highlight-from-viewer',
            parent=self,
            config_set=vprefs,
        ):
            for h in highlights:
                self.request_highlight_action.emit(h['uuid'], 'delete')
            if keep_focus_on is not None:
                # Deleting moves focus to the book, keep keyboard users in the panel
                keep_focus_on.setFocus(Qt.FocusReason.OtherFocusReason)

    def export(self) -> int | None:
        hl = list(self.highlights.all_highlights)
        if not hl:
            return error_dialog(self, _('No highlights'), _('This book has no highlights to export'), show=True)
        Export(hl, self).exec()

    def export_selected(self) -> int | None:
        hl = list(self.highlights.selected_highlights)
        if not hl:
            return error_dialog(self, _('No highlights'), _('No highlights selected to export'), show=True)
        Export(hl, self).exec()

    def change_style_of_selected(self) -> None:
        highlights = list(self.highlights.selected_highlights)
        if not highlights:
            return self.no_selected_highlight()
        d = ChangeStyleDialog(self)
        if d.exec() == QDialog.DialogCode.Accepted:
            style = style_definition_for_name(d.style_name)
            updates = [{'uuid': h['uuid'], 'style': style} for h in highlights]
            self.web_action.emit('set-style-in-highlights', {'updates': updates})

    def selected_text_changed(self, text: str, annot_id: str | None) -> None:
        if annot_id:
            self.highlights.find_annot_id(annot_id)

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        assert a0 is not None
        sc = get_shortcut_for(self, a0)
        if sc == 'toggle_highlights' or a0.key() == Qt.Key.Key_Escape:
            self.toggle_requested.emit()
        return super().keyPressEvent(a0)
