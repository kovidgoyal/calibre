#!/usr/bin/env python
# License: GPLv3 Copyright: 2025, Kovid Goyal <kovid@kovidgoyal.net>

from typing import TYPE_CHECKING

from qt.core import QTabWidget, pyqtSignal

from calibre.gui2 import gprefs
from calibre.gui2.library.alternate_views import CM_TO_INCH, auto_height
from calibre.gui2.preferences import LazyConfigWidgetBase
from calibre.gui2.preferences.look_feel_tabs import RulesSetting
from calibre.gui2.preferences.look_feel_tabs.cover_grid_ui import Ui_cover_grid_tab
from calibre.startup import connect_lambda
from calibre.utils.icu import sort_key
from calibre.utils.localization import _

if TYPE_CHECKING:
    from qt.core import QWidget

    from calibre.gui2.preferences import ConfigWidgetBase
    from calibre.gui2.ui import Main


class CoverGridTab(QTabWidget, LazyConfigWidgetBase, Ui_cover_grid_tab):
    changed_signal = pyqtSignal()
    restart_now = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

    def genesis(self, gui: Main) -> None:
        self.gui = gui
        db = self.gui.library_view.model().db
        assert db is not None
        r = self.register

        self.register_setting(RulesSetting('cover_grid_icon_rules', {}, self))
        r('cover_grid_width', gprefs)
        r('cover_grid_height', gprefs)
        r('cover_grid_spacing', gprefs)
        r('cover_grid_show_title', gprefs)
        r('cover_grid_text_flush_bottom', gprefs)
        r('cover_grid_book_look', gprefs)
        r('cover_grid_book_look_shadow', gprefs)
        r('emblem_size', gprefs)
        r(
            'emblem_position',
            gprefs,
            choices=[(_('Left'), 'left'), (_('Top'), 'top'), (_('Right'), 'right'), (_('Bottom'), 'bottom')],
        )
        r(
            'emblem_emboss_position',
            gprefs,
            choices=[
                (_('Top-left'), 'top_left'),
                (_('Top-right'), 'top_right'),
                (_('Bottom-left'), 'bottom_left'),
                (_('Bottom-right'), 'bottom_right'),
            ],
        )

        fm = db.field_metadata
        choices = sorted(
            (('{} ({})'.format(fm[k]['name'], k), k) for k in fm.displayable_field_keys() if fm[k]['name']),
            key=lambda x: sort_key(x[0]),
        )
        r('field_under_covers_in_grid', db.prefs, choices=choices)

        self.cg_background_box.link_config('cover_grid_background')
        self.config_cache.link(
            self.gui.grid_view.delegate.cover_cache,
            'cover_grid_disk_cache_size',
            'cover_grid_cache_size_multiple',
        )

        connect_lambda(self.cover_grid_smaller_cover.clicked, self, lambda self: self.resize_cover(True))
        connect_lambda(self.cover_grid_larger_cover.clicked, self, lambda self: self.resize_cover(False))
        self.cover_grid_reset_size.clicked.connect(self.cg_reset_size)
        self.opt_cover_grid_book_look.toggled.connect(self.book_look_toggled)
        self.opt_cover_grid_width.valueChanged.connect(self.update_aspect_ratio)
        self.opt_cover_grid_height.valueChanged.connect(self.update_aspect_ratio)

    def lazy_initialize(self) -> None:
        self.update_aspect_ratio()
        self.book_look_toggled(self.opt_cover_grid_book_look.isChecked())

    def book_look_toggled(self, enabled: bool) -> None:
        self.opt_cover_grid_book_look_shadow.setEnabled(enabled)
        self.book_look_shadow_label.setEnabled(enabled)

    @property
    def current_cover_size(self) -> tuple[float, float]:
        cval = self.opt_cover_grid_height.value()
        wval = self.opt_cover_grid_width.value()
        if cval < 0.1:
            dpi = self.opt_cover_grid_height.logicalDpiY()
            cval = auto_height(self.opt_cover_grid_height) / dpi / CM_TO_INCH
        if wval < 0.1:
            wval = 0.75 * cval
        return wval, cval

    def update_aspect_ratio(self) -> None:
        width, height = self.current_cover_size
        ar = width / height
        self.cover_grid_aspect_ratio.setText(_('Current aspect ratio (width/height): %.2g') % ar)

    def resize_cover(self, smaller: bool) -> None:
        wval, cval = self.current_cover_size
        ar = wval / cval
        delta = 0.2 * (-1 if smaller else 1)
        cval += delta
        cval = max(0, cval)
        self.opt_cover_grid_height.setValue(cval)
        self.opt_cover_grid_width.setValue(cval * ar)

    def cg_reset_size(self) -> None:
        self.opt_cover_grid_width.setValue(0)
        self.opt_cover_grid_height.setValue(0)

    def refresh_gui(self, gui: Main) -> None:
        gui.library_view.refresh_grid()
        gui.grid_view.refresh_settings()
        gui.update_auto_scroll_timeout()


if __name__ == '__main__':
    from calibre.gui2 import Application
    from calibre.gui2.preferences import test_widget

    app = Application([])

    def callback(w: ConfigWidgetBase) -> None:
        from calibre.gui2.preferences.look_feel import ConfigWidget

        assert isinstance(w, ConfigWidget)
        w.sections_view.setCurrentRow(1)

    test_widget('Interface', 'Look & Feel', callback=callback)
