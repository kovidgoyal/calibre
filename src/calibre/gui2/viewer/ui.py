#!/usr/bin/env python
# License: GPL v3 Copyright: 2018, Kovid Goyal <kovid at kovidgoyal.net>

import json
import os
import re
import sys
import time
from collections import defaultdict
from hashlib import sha256
from threading import Thread
from typing import TYPE_CHECKING, NamedTuple, Protocol, TypedDict

from qt.core import (
    QCursor,
    QDockWidget,
    QEvent,
    QImage,
    QMainWindow,
    QMenu,
    QMimeData,
    QModelIndex,
    QPainter,
    QPixmap,
    QSizeF,
    QSvgRenderer,
    Qt,
    QTimer,
    QToolBar,
    QUrl,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
    sip,
)

import calibre.gui2.viewer.web_view as _web_view_module
from calibre import prints
from calibre.constants import ismacos, iswindows
from calibre.customize.ui import available_input_formats
from calibre.db.annotations import merge_annotations
from calibre.db.book_storage import InvalidBookStorage, new_book_storage_entry, validate_book_storage
from calibre.gui2 import add_to_recent_docs, choose_files, error_dialog, qapplication_or_fail, sanitize_env_vars
from calibre.gui2.dialogs.drm_error import DRMErrorMessage
from calibre.gui2.image_popup import ImagePopup
from calibre.gui2.main_window import MainWindow
from calibre.gui2.viewer import get_boss, get_current_book_data, performance_monitor
from calibre.gui2.viewer.annotations import AnnotationsSaveWorker, annotations_dir, merge_annotations_file
from calibre.gui2.viewer.book_storage import BookStorageSaveWorker, load_book_storage
from calibre.gui2.viewer.bookmarks import BookmarkManager
from calibre.gui2.viewer.config import delete_all_reading_rates, get_session_pref, load_reading_rates, save_reading_rates, vprefs
from calibre.gui2.viewer.convert_book import prepare_book
from calibre.gui2.viewer.highlights import HighlightsPanel, style_definition_for_name
from calibre.gui2.viewer.integration import get_book_library_details, load_annotations_map_from_library
from calibre.gui2.viewer.overlay import LoadingOverlay
from calibre.gui2.viewer.search import SearchPanel
from calibre.gui2.viewer.toc import TOC, TOCItem, TOCSearch, TOCView
from calibre.gui2.viewer.toolbars import ActionsToolBar
from calibre.gui2.viewer.web_view import WebView, get_path_for_name, set_book_path
from calibre.live import async_stop_worker
from calibre.startup import connect_lambda
from calibre.utils.date import utcnow
from calibre.utils.filenames import make_long_path_useable
from calibre.utils.img import image_from_path
from calibre.utils.ipc.simple_worker import WorkerError
from calibre.utils.localization import _
from polyglot.builtins import as_bytes, as_unicode

if TYPE_CHECKING:
    from collections.abc import Callable

    from qt.core import QCloseEvent, QObject, QResizeEvent

    from calibre.gui2.viewer import BookLibraryDetails, CalibreBookData, CurrentBookData
    from calibre.gui2.viewer.search import Search

    class PendingSearch(TypedDict):
        type: str
        query: str
        case_sensitive: bool

    class DockDef(Protocol):
        @property
        def name(self) -> str: ...
        @property
        def title(self) -> str: ...
        @property
        def initial_area(self) -> Qt.DockWidgetArea: ...
        @property
        def allowed_areas(self) -> Qt.DockWidgetArea: ...


def is_float(x: str) -> bool:
    try:
        float(x)
        return True
    except Exception:
        pass
    return False


def dock_defs() -> dict[str, DockDef]:
    ans = {}

    class Dock(NamedTuple):
        name: str
        title: str
        initial_area: Qt.DockWidgetArea
        allowed_areas: Qt.DockWidgetArea

    def d(
        title: str,
        name: str,
        area: Qt.DockWidgetArea,
        allowed: Qt.DockWidgetArea = Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea,
    ) -> None:
        ans[name] = Dock(name + '-dock', title, area, allowed)

    d(_('Table of Contents'), 'toc', Qt.DockWidgetArea.LeftDockWidgetArea)
    d(_('Lookup'), 'lookup', Qt.DockWidgetArea.RightDockWidgetArea)
    d(_('Bookmarks'), 'bookmarks', Qt.DockWidgetArea.RightDockWidgetArea)
    d(_('Search'), 'search', Qt.DockWidgetArea.LeftDockWidgetArea)
    d(_('Inspector'), 'inspector', Qt.DockWidgetArea.RightDockWidgetArea, Qt.DockWidgetArea.AllDockWidgetAreas)
    d(_('Highlights'), 'highlights', Qt.DockWidgetArea.RightDockWidgetArea)
    return ans


class LoadRequest(TypedDict):
    load_id: int
    pathtoebook: str
    open_at: str | None
    calibre_book_data: CalibreBookData | None


def path_key(path: str) -> str:
    return sha256(as_bytes(path)).hexdigest()


class EbookViewer(MainWindow):
    msg_from_anotherinstance = pyqtSignal(object)
    book_preparation_started = pyqtSignal()
    book_prepared = pyqtSignal(object, object)
    MAIN_WINDOW_STATE_VERSION = 1

    toc_dock: QDockWidget
    search_dock: QDockWidget
    inspector_dock: QDockWidget
    bookmarks_dock: QDockWidget
    highlights_dock: QDockWidget
    lookup_dock: QDockWidget

    def __init__(
        self, open_at: str | None = None, continue_reading: bool | None = None, force_reload: bool = False, calibre_book_data: CalibreBookData | None = None
    ) -> None:
        MainWindow.__init__(self, None)
        get_boss(self)

        self.annotations_saver: AnnotationsSaveWorker | None = None
        self.book_storage_saver: BookStorageSaveWorker | None = None
        self.calibre_book_data_for_first_book = calibre_book_data
        self.calibre_ids_for_paths: dict[str, CalibreBookData] = {}
        self.load_id = 0
        # True once the page is displaying the book in current_book_data
        self.page_has_book = False
        self.shutting_down = self.close_forced = self.shutdown_done = False
        self.force_reload = force_reload
        connect_lambda(
            self.book_preparation_started,
            self,
            lambda self: self.loading_overlay(_('Preparing book for first read, please wait')),
            type=Qt.ConnectionType.QueuedConnection,
        )
        self.maximized_at_last_fullscreen = False
        self.save_pos_timer = t = QTimer(self)
        t.setSingleShot(True), t.setInterval(3000), t.setTimerType(Qt.TimerType.VeryCoarseTimer)
        t.timeout.connect(self._on_save_pos_timer)
        self.pending_open_at = open_at
        self.pending_search: PendingSearch | None = None
        self.base_window_title = _('E-book viewer')
        self.setDockOptions(QMainWindow.DockOption.AnimatedDocks | QMainWindow.DockOption.AllowTabbedDocks | QMainWindow.DockOption.AllowNestedDocks)
        self.setWindowTitle(self.base_window_title)
        self.in_full_screen_mode = None
        self.image_popup = ImagePopup(self, prefs=vprefs)
        self.actions_toolbar = at = ActionsToolBar(self)
        at.open_book_at_path.connect(self.ask_for_open)
        at.resize_window_requested.connect(self.resize_window_to)
        self.addToolBar(Qt.ToolBarArea.LeftToolBarArea, at)
        try:
            os.makedirs(annotations_dir())
        except OSError:
            pass
        self.current_book_data: CurrentBookData = {}
        get_current_book_data(self.current_book_data)
        self.book_prepared.connect(self.load_finished, type=Qt.ConnectionType.QueuedConnection)
        self.dock_defs = dock_defs()

        def create_dock(
            title: str,
            name: str,
            area: Qt.DockWidgetArea,
            areas: Qt.DockWidgetArea = Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea,
        ) -> QDockWidget:
            ans = QDockWidget(title, self)
            ans.setObjectName(name)
            self.addDockWidget(area, ans)
            ans.setVisible(False)
            ans.visibilityChanged.connect(self.dock_visibility_changed)
            return ans

        for dock_def in self.dock_defs.values():
            setattr(
                self,
                '{}_dock'.format(dock_def.name.partition('-')[0]),
                create_dock(dock_def.title, dock_def.name, dock_def.initial_area, dock_def.allowed_areas),
            )

        self.toc_container = w = QWidget(self)
        toc_layout = QVBoxLayout(w)
        self.toc = TOCView(w)
        self.toc.chapter_activated.connect(self.toc_clicked)
        self.toc.searched.connect(self.toc_searched)
        self.toc_search = TOCSearch(self.toc, parent=w)
        toc_layout.addWidget(self.toc), toc_layout.addWidget(self.toc_search), toc_layout.setContentsMargins(0, 0, 0, 0)
        self.toc_dock.setWidget(w)

        self.search_widget = w = SearchPanel(self)
        w.search_requested.connect(self.start_search)
        w.hide_search_panel.connect(self.search_dock.close)
        w.count_changed.connect(self.search_results_count_changed)
        w.goto_cfi.connect(self.goto_cfi)
        self.search_dock.setWidget(w)
        self.search_dock.visibilityChanged.connect(self.search_widget.visibility_changed)

        from calibre.gui2.viewer.lookup import Lookup

        self.lookup_widget = w = Lookup(self, viewer=self)
        self.lookup_dock.visibilityChanged.connect(self.lookup_widget.visibility_changed)
        self.lookup_dock.setWidget(w)

        self.bookmarks_widget = w = BookmarkManager(self)
        connect_lambda(w.create_requested, self, lambda self: self.web_view.trigger_shortcut('new_bookmark'))
        w.edited.connect(self.bookmarks_edited)
        w.activated.connect(self.bookmark_activated)
        w.toggle_requested.connect(self.toggle_bookmarks)
        self.bookmarks_dock.setWidget(w)

        self.highlights_widget = w = HighlightsPanel(self)
        self.highlights_dock.setWidget(w)
        w.toggle_requested.connect(self.toggle_highlights)

        self.web_view = WebView(self)
        self.web_view.cfi_changed.connect(self.cfi_changed)
        self.web_view.update_last_read_position.connect(self._on_last_read_pos_data)
        self.web_view.reload_book.connect(self.reload_book)
        self.web_view.toggle_toc.connect(self.toggle_toc)
        self.web_view.show_search.connect(self.show_search)
        self.web_view.find_next.connect(self.search_widget.find_next_requested)
        self.search_widget.show_search_result.connect(self.show_search_result)
        self.web_view.search_result_not_found.connect(self.search_widget.search_result_not_found)
        self.web_view.search_result_discovered.connect(self.search_widget.search_result_discovered)
        self.web_view.toggle_bookmarks.connect(self.toggle_bookmarks)
        self.web_view.toggle_highlights.connect(self.toggle_highlights)
        self.web_view.new_bookmark.connect(self.create_new_bookmark)
        self.web_view.book_displayed.connect(self.book_displayed)
        self.web_view.toggle_inspector.connect(self.toggle_inspector)
        self.web_view.toggle_lookup.connect(self.toggle_lookup)
        self.web_view.quit.connect(self.quit)
        self.web_view.update_current_toc_nodes.connect(self.toc.update_current_toc_nodes)
        self.web_view.update_current_toc_nodes.connect(self.search_widget.update_current_toc_nodes)
        self.web_view.toggle_full_screen.connect(self.toggle_full_screen)
        self.web_view.ask_for_open.connect(self.ask_for_open_from_js, type=Qt.ConnectionType.QueuedConnection)
        self.web_view.selection_changed.connect(self.lookup_widget.selected_text_changed, type=Qt.ConnectionType.QueuedConnection)
        self.web_view.selection_changed.connect(self.highlights_widget.selected_text_changed, type=Qt.ConnectionType.QueuedConnection)
        self.web_view.view_image.connect(self.view_image, type=Qt.ConnectionType.QueuedConnection)
        self.web_view.copy_image.connect(self.copy_image, type=Qt.ConnectionType.QueuedConnection)
        self.web_view.show_loading_message.connect(self.show_loading_message)
        self.web_view.show_error.connect(self.show_error)
        self.web_view.print_book.connect(self.print_book, type=Qt.ConnectionType.QueuedConnection)
        self.web_view.reset_interface.connect(self.reset_interface, type=Qt.ConnectionType.QueuedConnection)
        self.web_view.quit.connect(self.quit, type=Qt.ConnectionType.QueuedConnection)
        self.web_view.shortcuts_changed.connect(self.shortcuts_changed)
        self.web_view.scrollbar_context_menu.connect(self.scrollbar_context_menu)
        self.web_view.close_prep_finished.connect(self.close_prep_finished)
        self.web_view.highlights_changed.connect(self.highlights_changed)
        self.web_view.highlights_unanchored.connect(self.highlights_widget.set_unanchored)
        self.web_view.update_reading_rates.connect(self.update_reading_rates)
        self.web_view.reset_reading_rates.connect(self.reset_reading_rates)
        self.web_view.book_storage_changed.connect(self.book_storage_changed)
        self.web_view.edit_book.connect(self.edit_book)
        self.web_view.content_file_changed.connect(self.content_file_changed)

        self.actions_toolbar.initialize(self.web_view, self.search_dock.toggleViewAction())
        self.setCentralWidget(self.web_view)
        self.loading_overlay = LoadingOverlay(self)
        self.restore_state()
        self.actions_toolbar.update_visibility()
        self.dock_visibility_changed()
        self.highlights_widget.request_highlight_action.connect(self.web_view.highlight_action)
        self.highlights_widget.web_action.connect(self.web_view.generic_action)
        self.highlights_widget.notes_edited_signal.connect(self.notes_edited)
        if continue_reading:
            self.continue_reading()

        self.setup_mouse_auto_hide()
        self.lookup_widget.add_note_requested.connect(self.add_notes_or_create_highlight)

    def shortcuts_changed(self, smap: dict[str, str]) -> None:
        rmap = defaultdict(list)
        for k, v in smap.items():
            rmap[v].append(k)
        self.actions_toolbar.set_tooltips(rmap)
        if hasattr(self, 'highlights_widget'):
            self.highlights_widget.set_tooltips(rmap)
        self.search_widget.set_tooltips(rmap)

    def resizeEvent(self, a0: QResizeEvent | None) -> None:
        self.loading_overlay.resize(self.size())
        return MainWindow.resizeEvent(self, a0)

    def scrollbar_context_menu(self, x: object, y: object, frac: float) -> None:
        m = QMenu(self)
        amap = {}

        def a(text: str, name: str) -> None:
            m.addAction(text)
            amap[text] = name

        a(_('Scroll here'), 'here')
        m.addSeparator()
        a(_('Start of book'), 'start_of_book')
        a(_('End of book'), 'end_of_book')
        m.addSeparator()
        a(_('Previous section'), 'previous_section')
        a(_('Next section'), 'next_section')
        m.addSeparator()
        a(_('Start of current file'), 'start_of_file')
        a(_('End of current file'), 'end_of_file')
        m.addSeparator()
        a(_('Hide this scrollbar'), 'toggle_scrollbar')

        q = m.exec(QCursor.pos())
        if not q:
            return
        q = amap[q.text()]
        if q == 'here':
            self.web_view.goto_frac(frac)
        else:
            self.web_view.trigger_shortcut(q)

    # IPC {{{
    def handle_commandline_arg(self, arg: str) -> None:
        if arg:
            if os.path.isfile(arg) and os.access(arg, os.R_OK):
                self.load_ebook(arg)
            else:
                prints('Cannot read from:', arg, file=sys.stderr)

    def message_from_other_instance(self, msg: str) -> None:
        try:
            msg = json.loads(msg)
            # Messages from older versions do not have the force_reload field
            path, open_at = msg[:2]
            reload_book = bool(msg[2]) if len(msg) > 2 else False
            calibre_book_data = msg[3] if len(msg) > 3 else None
        except Exception as err:
            print('Invalid message from other instance', file=sys.stderr)
            print(err, file=sys.stderr)
            return
        self.load_ebook(path, open_at=open_at, reload_book=reload_book, calibre_book_data=calibre_book_data)
        self.raise_and_focus()
        self.activateWindow()

    # }}}

    # Fullscreen {{{
    def set_full_screen(self, on: bool) -> None:
        if on:
            self.maximized_at_last_fullscreen = self.isMaximized()
            if not self.actions_toolbar.visible_in_fullscreen:
                self.actions_toolbar.setVisible(False)
            self.showFullScreen()
        else:
            self.actions_toolbar.update_visibility()
            if self.maximized_at_last_fullscreen:
                self.showMaximized()
            else:
                self.showNormal()

    def changeEvent(self, a0: QEvent | None) -> None:
        assert a0 is not None
        if a0.type() == QEvent.Type.WindowStateChange:
            in_full_screen_mode = self.isFullScreen()
            if self.in_full_screen_mode is None or self.in_full_screen_mode != in_full_screen_mode:
                self.in_full_screen_mode = in_full_screen_mode
                self.web_view.notify_full_screen_state_change(self.in_full_screen_mode)
        return MainWindow.changeEvent(self, a0)

    def toggle_full_screen(self) -> None:
        self.set_full_screen(not self.isFullScreen())

    def resize_window_to(self, width: int, height: int) -> None:
        if self.isFullScreen():
            self.maximized_at_last_fullscreen = False
            self.set_full_screen(False)
        elif self.isMaximized():
            self.showNormal()
        self.resize(width, height)
        qapplication_or_fail().ensure_window_on_screen(self)

    # }}}

    # Docks (ToC, Bookmarks, Lookup, etc.) {{{

    def toggle_inspector(self) -> None:
        action = self.inspector_dock.toggleViewAction()
        visible = action.isChecked() if action is not None else False
        self.inspector_dock.setVisible(not visible)

    def toggle_toc(self) -> None:
        is_visible = self.toc_dock.isVisible()
        self.toc_dock.setVisible(not is_visible)
        if not is_visible:
            self.toc.scroll_to_current_toc_node()

    def show_search_result(self, sr: dict[str, object]) -> None:
        self.web_view.show_search_result(sr)

    def show_search(
        self, text: str, trigger: bool = False, search_type: str | None = None, case_sensitive: bool | None = None, no_history: bool = False
    ) -> None:
        self.search_dock.setVisible(True)
        self.search_dock.activateWindow()
        self.search_dock.raise_and_focus()
        self.search_widget.focus_input(text, search_type, case_sensitive, no_history=no_history)
        if trigger:
            self.search_widget.trigger()

    def search_results_count_changed(self, num: int = -1) -> None:
        if num < 0:
            tt = _('Search')
        elif num == 0:
            tt = _('Search :: no matches')
        elif num == 1:
            tt = _('Search :: one match')
        else:
            tt = _('Search :: {} matches').format(num)
        self.search_dock.setWindowTitle(tt)

    def start_search(self, search_query: Search) -> int | None:
        name = self.web_view.current_content_file
        if name:
            if search_query.is_empty and search_query.text:
                return error_dialog(
                    self,
                    _('Empty search expression'),
                    _('Cannot search for {!r} as it contains only punctuation and spaces.').format(search_query.text),
                    show=True,
                )
            self.web_view.get_current_cfi(self.search_widget.set_anchor_cfi)
            self.search_widget.start_search(search_query, name)
            self.web_view.setFocus(Qt.FocusReason.OtherFocusReason)

    def toggle_bookmarks(self) -> None:
        is_visible = self.bookmarks_dock.isVisible()
        self.bookmarks_dock.setVisible(not is_visible)
        if is_visible:
            self.web_view.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self.bookmarks_widget.bookmarks_list.setFocus(Qt.FocusReason.OtherFocusReason)

    def toggle_highlights(self) -> None:
        is_visible = self.highlights_dock.isVisible()
        self.highlights_dock.setVisible(not is_visible)
        if is_visible:
            self.web_view.setFocus(Qt.FocusReason.OtherFocusReason)
        else:
            self.highlights_widget.focus()

    def toggle_lookup(self, force_show: bool = False) -> None:
        self.lookup_dock.setVisible(force_show or not self.lookup_dock.isVisible())
        if force_show and self.lookup_dock.isVisible():
            self.lookup_widget.on_forced_show()

    def check_for_read_aloud(self, where: str) -> bool:
        if self.actions_toolbar.toggle_read_aloud_action.isChecked():
            error_dialog(
                self,
                _('Cannot jump to location'),
                _('The Read aloud feature is active, cannot jump to {}. Close it first.').format(where),
                show=True,
            )
            return True
        return False

    def toc_clicked(self, index: QModelIndex, from_keyboard: bool = False) -> None:
        if self.check_for_read_aloud(_('Table of Contents locations')):
            return
        item = self.toc_model.itemFromIndex(index)
        assert item is not None
        assert isinstance(item, TOCItem)
        self.web_view.goto_toc_node(item.node_id)
        if not from_keyboard:
            # Keyboard users stay in the Table of Contents so they can continue navigating it
            self.force_focus_on_web_view()

    def force_focus_on_web_view(self) -> None:
        self.activateWindow()
        self.web_view.setFocus(Qt.FocusReason.OtherFocusReason)

    def toc_searched(self, index: QModelIndex) -> None:
        item = self.toc_model.itemFromIndex(index)
        assert item is not None
        assert isinstance(item, TOCItem)
        self.web_view.goto_toc_node(item.node_id)

    def book_displayed(self, load_id: int) -> None:
        if load_id == self.load_id:
            self.page_has_book = True

    @property
    def page_state_is_current(self) -> bool:
        # Until the page displays the new book, it reports the state of the old one
        return self.page_has_book and bool(self.current_book_data)

    def create_new_bookmark(self, pos_data: dict) -> None:
        if self.page_state_is_current:
            self.bookmarks_widget.create_new_bookmark(pos_data)

    def bookmarks_edited(self, bookmarks: list[dict]) -> None:
        if not self.current_book_data:
            return
        self.current_book_data['annotations_map']['bookmark'] = bookmarks
        self.save_annotations(in_book_file=False)

    def goto_cfi(self, cfi: str, add_to_history: bool = False) -> None:
        self.web_view.goto_cfi(cfi, add_to_history=add_to_history)

    def bookmark_activated(self, cfi: str) -> None:
        if self.check_for_read_aloud(_('bookmark')):
            return
        self.goto_cfi(cfi, add_to_history=True)

    def view_image(self, name: str) -> int | None:
        path = get_path_for_name(name)
        if path:
            from calibre.utils.imghdr import what

            with open(make_long_path_useable(path), 'rb') as f:
                fmt = what(f)
            if fmt == 'svg':
                r = QSvgRenderer(path)
                if not r.isValid():
                    return error_dialog(self, _('Invalid image'), _('Failed to load the image {}').format(name), show=True)
                dpr = self.devicePixelRatioF()
                sz = (QSizeF(r.defaultSize()) * dpr).toSize()
                img = QImage(sz, QImage.Format.Format_ARGB32_Premultiplied)
                img.fill(Qt.GlobalColor.transparent)
                p = QPainter(img)
                r.render(p)
                p.end()
                img.setDevicePixelRatio(dpr)
                pmap = QPixmap.fromImage(img)
                self.image_popup.current_img = pmap
                self.image_popup.current_url = QUrl.fromLocalFile(path)
                self.image_popup.current_image_is_svg = True
                self.image_popup()
            else:
                pmap = QPixmap()
                if pmap.load(path):
                    self.image_popup.current_img = pmap
                    self.image_popup.current_url = QUrl.fromLocalFile(path)
                    self.image_popup.current_image_is_svg = False
                    self.image_popup()
                else:
                    error_dialog(self, _('Invalid image'), _('Failed to load the image {}').format(name), show=True)
        else:
            error_dialog(self, _('Image not found'), _('Failed to find the image {}').format(name), show=True)

    def copy_image(self, name: str) -> int | None:
        path = get_path_for_name(name)
        if not path:
            return error_dialog(self, _('Image not found'), _('Failed to find the image {}').format(name), show=True)
        try:
            img = image_from_path(path)
        except Exception:
            return error_dialog(self, _('Invalid image'), _('Failed to load the image {}').format(name), show=True)
        url = QUrl.fromLocalFile(path)
        md = QMimeData()
        md.setImageData(img)
        md.setUrls([url])
        cb = qapplication_or_fail().clipboard()
        assert cb is not None
        cb.setMimeData(md)

    def dock_visibility_changed(self) -> None:
        vmap = {dock.objectName().partition('-')[0]: (ac := dock.toggleViewAction()) is not None and ac.isChecked() for dock in self.dock_widgets}
        self.actions_toolbar.update_dock_actions(vmap)

    # }}}

    # Load book {{{

    def show_loading_message(self, msg: str) -> None:
        if msg:
            self.loading_overlay(msg)
            self.actions_toolbar.update_action_state(False)
        else:
            if not hasattr(self, 'initial_loading_performace_reported'):
                performance_monitor('loading finished')
                self.initial_loading_performace_reported = True
            self.loading_overlay.hide()
            self.actions_toolbar.update_action_state(True)

    def content_file_changed(self, fname: str) -> None:
        if self.pending_search:
            search, self.pending_search = self.pending_search, None
            self.show_search(
                text=search['query'],
                trigger=True,
                search_type=search['type'],
                case_sensitive=search['case_sensitive'],
                no_history=True,
            )

    def show_error(self, title: str, msg: str, details: str | None) -> None:
        self.loading_overlay.hide()
        error_dialog(self, title, msg, det_msg=details or None, show=True)

    def print_book(self) -> None:
        if _web_view_module._book_pathtoebook is None:
            error_dialog(self, _('Cannot print book'), _('No book is currently open'), show=True)
            return
        from .printing import print_book

        print_book(_web_view_module._book_pathtoebook, book_title=self.current_book_data['metadata']['title'], parent=self)

    @property
    def dock_widgets(self) -> list[QDockWidget]:
        return self.findChildren(QDockWidget, options=Qt.FindChildOption.FindDirectChildrenOnly)

    def reset_interface(self) -> None:
        for dock in self.dock_widgets:
            dock.setFloating(False)
            area = self.dock_defs[dock.objectName().partition('-')[0]].initial_area
            self.removeDockWidget(dock)
            self.addDockWidget(area, dock)
            dock.setVisible(False)

        for toolbar in self.findChildren(QToolBar):
            toolbar.setVisible(False)
            self.removeToolBar(toolbar)
            self.addToolBar(Qt.ToolBarArea.LeftToolBarArea, toolbar)

    def ask_for_open_from_js(self, path: str | None) -> None:
        if path and not os.path.exists(path):
            self.web_view.remove_recently_opened(path)
            error_dialog(self, _('Book does not exist'), _('Cannot open {} as it no longer exists').format(path), show=True)
        else:
            self.ask_for_open(path)

    def ask_for_open(self, path: str | None = None) -> None:
        if path is None:
            files = choose_files(
                self,
                'ebook viewer open dialog',
                _('Choose e-book'),
                [(_('E-books'), list(available_input_formats()))],
                all_files=False,
                select_only_single_file=True,
            )
            if not files:
                return
            path = files[0]
        self.load_ebook(path)

    def continue_reading(self) -> None:
        rl = vprefs['session_data'].get('standalone_recently_opened')
        if rl:
            entry = rl[0]
            self.load_ebook(entry['pathtoebook'])

    def load_ebook(self, pathtoebook: str, open_at: str | None = None, reload_book: bool = False, calibre_book_data: CalibreBookData | None = None) -> None:
        if '.' not in os.path.basename(pathtoebook):
            pathtoebook = os.path.abspath(os.path.realpath(pathtoebook))
        performance_monitor('Load of book started', reset=True)
        self.actions_toolbar.update_action_state(False)
        self.web_view.show_home_page_on_ready = False
        # Data for the initial book is used only for the first load
        open_at, self.pending_open_at = open_at or self.pending_open_at, None
        calibre_book_data = calibre_book_data or self.calibre_book_data_for_first_book
        self.calibre_book_data_for_first_book = None
        if calibre_book_data is not None:
            # Remember which library book this is, for when it is loaded again
            self.calibre_ids_for_paths[pathtoebook] = {
                'book_id': calibre_book_data['book_id'],
                'uuid': calibre_book_data['uuid'],
                'fmt': calibre_book_data['fmt'],
                'library_id': calibre_book_data['library_id'],
            }
        self.setWindowTitle(_('Loading book') + f'… — {self.base_window_title}')
        self.loading_overlay(_('Loading book, please wait'))
        self.save_annotations()
        self.save_reading_rates()
        self.current_book_data = {}
        get_current_book_data(self.current_book_data)
        self.page_has_book = False
        self.bookmarks_widget.set_bookmarks(())
        self.highlights_widget.load([])
        self.search_widget.clear_searches()
        self.load_id += 1
        request: LoadRequest = {
            'load_id': self.load_id,
            'pathtoebook': pathtoebook,
            'open_at': open_at,
            'calibre_book_data': calibre_book_data,
        }
        t = Thread(
            name='LoadBook',
            target=self._load_ebook_worker,
            args=(request, reload_book or self.force_reload),
        )
        t.daemon = True
        t.start()

    def reload_book(self) -> None:
        if self.current_book_data:
            self.load_ebook(self.current_book_data['pathtoebook'], reload_book=True)

    def _load_ebook_worker(self, request: LoadRequest, reload_book: bool) -> None:
        pathtoebook = request['pathtoebook']
        try:
            # Do not read the book or its data while they are still being written
            key = path_key(pathtoebook)
            if (annotations_saver := self.annotations_saver) is not None:
                annotations_saver.wait_until_saved(key + '.json')
            if (book_storage_saver := self.book_storage_saver) is not None:
                book_storage_saver.wait_until_saved(key)
            ans = prepare_book(pathtoebook, force=reload_book, prepare_notify=self.prepare_notify)
        except WorkerError as e:
            if not sip.isdeleted(self):
                self.book_prepared.emit(False, {**request, 'exception': e, 'tb': e.orig_tb})
        except Exception as e:
            import traceback

            if not sip.isdeleted(self):
                self.book_prepared.emit(False, {**request, 'exception': e, 'tb': traceback.format_exc()})
        else:
            performance_monitor('prepared emitted')
            if not sip.isdeleted(self):
                self.book_prepared.emit(True, {**request, 'base': ans, 'reloaded': reload_book})

    def prepare_notify(self) -> None:
        performance_monitor('preparation started')
        self.book_preparation_started.emit()

    def load_finished(self, ok: bool, data: CurrentBookData) -> None:
        if self.shutting_down or data['load_id'] != self.load_id:
            # Another book was requested while this one was being prepared
            return
        open_at, cbd = data['open_at'], data['calibre_book_data']
        self.pending_search = None
        self.web_view.clear_caches()
        if not ok:
            self.load_failed(data['pathtoebook'], data['tb'])
            return
        try:
            set_book_path(data['base'], data['pathtoebook'])
        except Exception:
            if data['reloaded']:
                raise
            self.load_ebook(data['pathtoebook'], open_at=open_at, reload_book=True, calibre_book_data=cbd)
            return
        if iswindows:
            try:
                add_to_recent_docs(data['pathtoebook'])
            except Exception:
                import traceback

                traceback.print_exc()
        self.current_book_data = data
        get_current_book_data(self.current_book_data)
        self.current_book_data['annotations_map'] = defaultdict(list)
        self.current_book_data['path_key'] = path_key(data['pathtoebook'])
        self.current_book_data['annotations_path_key'] = self.current_book_data['path_key'] + '.json'
        try:
            problems = self.load_book_data(cbd)
        except Exception:
            import traceback

            self.current_book_data = {}
            get_current_book_data(self.current_book_data)
            self.load_failed(data['pathtoebook'], traceback.format_exc())
            return
        self.update_window_title()
        initial_cfi = self.initial_cfi_for_current_book()
        initial_position = {'type': 'cfi', 'data': initial_cfi} if initial_cfi else None
        if open_at:
            if open_at.startswith('toc:'):
                initial_toc_node = self.toc_model.node_id_for_text(open_at[len('toc:') :])
                initial_position = {'type': 'toc', 'data': initial_toc_node}
            elif open_at.startswith('toc-href:'):
                initial_toc_node = self.toc_model.node_id_for_href(open_at[len('toc-href:') :], exact=True)
                initial_position = {'type': 'toc', 'data': initial_toc_node}
            elif open_at.startswith('toc-href-contains:'):
                initial_toc_node = self.toc_model.node_id_for_href(open_at[len('toc-href-contains:') :], exact=False)
                initial_position = {'type': 'toc', 'data': initial_toc_node}
            elif open_at.startswith('epubcfi(/'):
                initial_position = {'type': 'cfi', 'data': open_at}
            elif open_at.startswith('ref:'):
                initial_position = {'type': 'ref', 'data': open_at[len('ref:') :]}
            elif open_at.startswith('search:'):
                self.pending_search = {'type': 'normal', 'query': open_at[len('search:') :], 'case_sensitive': False}
                initial_position = {'type': 'bookpos', 'data': 0}
            elif open_at.startswith('regex:'):
                self.pending_search = {'type': 'regex', 'query': open_at[len('regex:') :], 'case_sensitive': True}
                initial_position = {'type': 'bookpos', 'data': 0}
            elif is_float(open_at):
                initial_position = {'type': 'bookpos', 'data': float(open_at)}
        highlights = self.current_book_data['annotations_map']['highlight']
        self.highlights_widget.load(highlights)
        rates = load_reading_rates(self.current_book_data['annotations_path_key'])
        self.web_view.start_book_load(
            initial_position=initial_position,
            highlights=highlights,
            current_book_data=self.current_book_data,
            reading_rates=rates,
            book_storage=self.current_book_data['book_storage'],
            load_id=self.load_id,
        )
        performance_monitor('webview loading requested')

        self.lookup_widget.book_loaded(self.current_book_data)
        if problems:
            error_dialog(
                self,
                _('Failed to read saved data'),
                _('Some of the saved data, such as annotations, for this book could not be read. Click "Show details" for more info.'),
                det_msg='\n\n'.join(problems),
                show=True,
            )

    def load_failed(self, pathtoebook: str, traceback_text: str) -> None:
        self.actions_toolbar.update_action_state(False)
        self.setWindowTitle(self.base_window_title)
        tb = as_unicode(traceback_text.strip(), errors='replace')
        tb = re.split(r'^calibre\.gui2\.viewer\.convert_book\.ConversionFailure:\s*', tb, maxsplit=1, flags=re.MULTILINE)[-1]
        last_line = tuple(tb.strip().splitlines())[-1]
        if last_line.startswith('calibre.ebooks.DRMError'):
            DRMErrorMessage(self).exec()
        else:
            error_dialog(
                self,
                _('Loading book failed'),
                _('Failed to open the book at {0}. Click "Show details" for more info.').format(pathtoebook),
                det_msg=tb,
                show=True,
            )
        self.loading_overlay.hide()
        self.web_view.show_home_page()

    def load_book_data(self, calibre_book_data: CalibreBookData | None = None) -> list[str]:
        "Load the data for the current book, returning descriptions of any saved data that could not be read"
        self.current_book_data['book_library_details'] = get_book_library_details(self.current_book_data['pathtoebook'])
        if ids := calibre_book_data or self.calibre_ids_for_paths.get(self.current_book_data['pathtoebook']):
            self.current_book_data['calibre_book_id'] = ids['book_id']
            self.current_book_data['calibre_book_uuid'] = ids['uuid']
            self.current_book_data['calibre_book_fmt'] = ids['fmt']
            self.current_book_data['calibre_library_id'] = ids['library_id']
        problems = self.load_book_annotations(calibre_book_data)
        try:
            self.current_book_data['book_storage'] = load_book_storage(
                self.current_book_data['path_key'],
                self.current_book_data['book_library_details'],
                get_session_pref('sync_annots_user', default=''),
                calibre_book_data,
            )
        except Exception as err:
            import traceback

            traceback.print_exc()
            problems.append(str(err))
            self.current_book_data['book_storage'] = new_book_storage_entry(timestamp=0)
        path = os.path.join(self.current_book_data['base'], 'calibre-book-manifest.json')
        with open(path, 'rb') as f:
            raw = f.read()
        self.current_book_data['manifest'] = manifest = json.loads(raw)
        toc = manifest.get('toc')
        self.toc_model = TOC(toc)
        self.toc.setModel(self.toc_model)
        self.bookmarks_widget.set_bookmarks(self.current_book_data['annotations_map']['bookmark'])
        metadata, manifest = _web_view_module._book_parsed_metadata, _web_view_module._book_parsed_manifest
        assert metadata is not None and manifest is not None  # set by set_book_path()
        self.current_book_data['metadata'] = metadata
        self.current_book_data['manifest'] = manifest
        return problems

    def load_book_annotations(self, calibre_book_data: CalibreBookData | None = None) -> list[str]:
        amap = self.current_book_data['annotations_map']
        problems: list[str] = []

        def load_from(source: Callable[[], None]) -> None:
            # Failing to read one source must not prevent reading the others
            try:
                source()
            except Exception as err:
                import traceback

                traceback.print_exc()
                problems.append(str(err))

        def load_from_library(bld: BookLibraryDetails) -> None:
            lib_amap = load_annotations_map_from_library(bld)
            sau = get_session_pref('sync_annots_user', default='')
            if sau:
                other_amap = load_annotations_map_from_library(bld, user_type='web', user=sau)
                if other_amap:
                    merge_annotations(other_amap, lib_amap)
            if lib_amap:
                for annot_type, annots in lib_amap.items():
                    merge_annotations(annots, amap)

        load_from(lambda: merge_annotations_file(os.path.join(self.current_book_data['base'], 'calibre-book-annotations.json'), amap))
        load_from(lambda: merge_annotations_file(os.path.join(annotations_dir(), self.current_book_data['annotations_path_key']), amap))
        if calibre_book_data is None:
            bld = self.current_book_data['book_library_details']
            if bld is not None:
                load_from(lambda: load_from_library(bld))
        else:
            for annot_type, annots in calibre_book_data['annotations_map'].items():
                merge_annotations(annots, amap)
        return problems

    def update_window_title(self) -> None:
        try:
            title = self.current_book_data['metadata']['title']
        except Exception:
            title = _('Unknown')
        book_format = self.current_book_data['manifest']['book_format']
        title = f'{title} [{book_format}] — {self.base_window_title}'
        self.setWindowTitle(title)

    # }}}

    # CFI management {{{
    def initial_cfi_for_current_book(self) -> str | None:
        lrp = self.current_book_data['annotations_map']['last-read']
        if lrp and get_session_pref('remember_last_read', default=True):
            lrp = lrp[0]
            if lrp['pos_type'] == 'epubcfi':
                return lrp['pos']

    def cfi_changed(self, cfi: str) -> None:
        if not self.page_state_is_current:
            return
        self.current_book_data['annotations_map']['last-read'] = [{'pos': cfi, 'pos_type': 'epubcfi', 'timestamp': utcnow().isoformat()}]
        self.save_pos_timer.start()

    def _on_save_pos_timer(self) -> None:
        self.save_annotations(in_book_file=False)

    def _on_last_read_pos_data(self, cfi: str, pos_frac: float | None) -> None:
        if not self.page_state_is_current:
            return
        self.current_book_data['pos_frac'] = pos_frac or 0.0
        self.save_pos_timer.start()

    # }}}

    # State serialization {{{
    def save_annotations(self, in_book_file: bool = True) -> None:
        if not self.current_book_data:
            return
        if self.annotations_saver is None:
            self.annotations_saver = AnnotationsSaveWorker()
            self.annotations_saver.start()
        self.annotations_saver.save_annotations(
            self.current_book_data,
            in_book_file and get_session_pref('save_annotations_in_ebook', default=True),
            get_session_pref('sync_annots_user', default=''),
        )

    def book_storage_changed(self, pathtoebook: str, entry: object) -> None:
        if not self.page_state_is_current or pathtoebook != self.current_book_data.get('pathtoebook'):
            # A change made just before a different book was opened
            return
        try:
            entry = validate_book_storage(entry)
        except InvalidBookStorage as err:
            print(f'Ignoring invalid book storage from the book: {err}', file=sys.stderr)
            return
        self.current_book_data['book_storage'] = entry
        if self.book_storage_saver is None:
            self.book_storage_saver = BookStorageSaveWorker()
            self.book_storage_saver.start()
        cbd = self.current_book_data
        self.book_storage_saver.save(
            entry,
            cbd['path_key'],
            cbd['book_library_details'],
            get_session_pref('sync_annots_user', default=''),
            {
                'library_id': cbd.get('calibre_library_id'),
                'book_id': cbd.get('calibre_book_id'),
                'book_fmt': cbd.get('calibre_book_fmt'),
                'book_uuid': cbd.get('calibre_book_uuid'),
            },
        )

    def update_reading_rates(self, rates: object) -> None:
        if not self.page_state_is_current:
            return
        self.current_book_data['reading_rates'] = rates
        self.save_reading_rates()

    def reset_reading_rates(self) -> None:
        if self.current_book_data:
            self.current_book_data.pop('reading_rates', None)
        delete_all_reading_rates()

    def save_reading_rates(self) -> None:
        if not self.current_book_data:
            return
        key = self.current_book_data.get('annotations_path_key')
        rates = self.current_book_data.get('reading_rates')
        if key and rates:
            save_reading_rates(key, rates)

    def edit_book(self, file_name: str, progress_frac: float, selected_text: str) -> int | None:
        import subprocess

        from calibre.ebooks.oeb.polish.main import SUPPORTED
        from calibre.utils.ipc.launch import exe_path, macos_edit_book_bundle_path

        path = _web_view_module._book_pathtoebook
        if path is None:
            return error_dialog(self, _('Cannot edit book'), _('No book is currently open'), show=True)
        fmt = path.rpartition('.')[-1].upper().replace('ORIGINAL_', '')
        if fmt not in SUPPORTED:
            return error_dialog(
                self,
                _('Cannot edit book'),
                _('The book must be in the {} formats to edit.\n\nFirst convert the book to one of these formats.').format(_(' or ').join(SUPPORTED)),
                show=True,
            )
        exe = 'ebook-edit'
        if ismacos:
            exe = os.path.join(macos_edit_book_bundle_path(), exe)
        else:
            exe = exe_path(exe)
        cmd = [exe] if isinstance(exe, str) else list(exe)
        if selected_text:
            cmd += ['--select-text', selected_text]
        from calibre.gui2.widgets import BusyCursor

        with sanitize_env_vars():
            subprocess.Popen(cmd + [path, file_name])
            with BusyCursor():
                time.sleep(2)

    def save_state(self) -> None:
        with vprefs:
            vprefs['main_window_state'] = bytearray(self.saveState(self.MAIN_WINDOW_STATE_VERSION))
            self.save_geometry(vprefs, 'main_window_geometry')

    def restore_state(self) -> None:
        state = vprefs['main_window_state']
        if not get_session_pref('remember_window_geometry', default=False) or not self.restore_geometry(vprefs, 'main_window_geometry'):
            qapplication_or_fail().ensure_window_on_screen(self)
        if state:
            self.restoreState(state, self.MAIN_WINDOW_STATE_VERSION)
            self.inspector_dock.setVisible(False)
            if not get_session_pref('restore_docks', True):
                for dock_def in self.dock_defs.values():
                    d = getattr(self, '{}_dock'.format(dock_def.name.partition('-')[0]))
                    d.setVisible(False)

    def quit(self) -> None:
        self.close()

    def force_close(self) -> None:
        if not self.close_forced:
            self.close_forced = True
            self.quit()

    def close_prep_finished(self, cfi: str | None) -> None:
        if cfi:
            self.cfi_changed(cfi)
        self.force_close()

    def request_close(self) -> None:
        self.close()

    def shutdown_savers(self) -> None:
        if self.annotations_saver is not None:
            self.annotations_saver.shutdown()
            self.annotations_saver = None
        if self.book_storage_saver is not None:
            self.book_storage_saver.shutdown()
            self.book_storage_saver = None

    def closeEvent(self, a0: QCloseEvent | None) -> None:
        assert a0 is not None
        if self.shutdown_done:
            return
        if self.current_book_data and self.web_view.view_is_ready and not self.close_forced:
            a0.ignore()
            if not self.shutting_down:
                self.shutting_down = True
                QTimer.singleShot(2000, self.force_close)
                self.web_view.prepare_for_close()
            return
        self.shutting_down = True
        wait_for_worker = async_stop_worker()
        self.search_widget.shutdown()
        self.web_view.shutdown()
        for step in (self.save_state, self.save_annotations, self.save_reading_rates, self.shutdown_savers):
            try:
                step()
            except Exception:
                import traceback

                traceback.print_exc()
        wait_for_worker()
        self.shutdown_done = True
        return MainWindow.closeEvent(self, a0)

    # }}}

    # Auto-hide mouse cursor {{{
    def setup_mouse_auto_hide(self) -> None:
        qapplication_or_fail().installEventFilter(self)
        self.cursor_hidden = False
        self.hide_cursor_timer = t = QTimer(self)
        t.setSingleShot(True), t.setInterval(3000)
        t.timeout.connect(self.hide_cursor)
        t.start()

    def eventFilter(self, a0: QObject | None, a1: QEvent | None) -> bool:
        assert a1 is not None
        et = a1.type()
        if et == QEvent.Type.MouseMove:
            if self.cursor_hidden:
                self.cursor_hidden = False
                qapplication_or_fail().restoreOverrideCursor()
            self.hide_cursor_timer.start()
        elif et == QEvent.Type.FocusIn:
            if iswindows and a0 and a0.objectName() == 'EbookViewerClassWindow' and self.isFullScreen():
                self.web_view.repair_after_fullscreen_switch()
        return False

    def hide_cursor(self) -> None:
        if get_session_pref('auto_hide_mouse', True):
            self.cursor_hidden = True
            qapplication_or_fail().setOverrideCursor(Qt.CursorShape.BlankCursor)

    # }}}

    def highlights_changed(self, changed_annotations: list) -> None:
        if not self.page_state_is_current:
            return
        try:
            master_map = self.current_book_data['annotations_map']
            master_map['highlight'] = changed_annotations
            self.highlights_widget.load(changed_annotations)
            self.save_annotations()
        except Exception:
            import traceback

            traceback.print_exc()

    def notes_edited(self, uuid: str, notes: str) -> None:
        if not self.current_book_data:
            return
        for h in self.current_book_data['annotations_map']['highlight']:
            if h.get('uuid') == uuid:
                h['notes'] = notes
                h['timestamp'] = utcnow().isoformat()
                break
        else:
            return
        self.save_annotations()
        self.web_view.generic_action('set-notes-in-highlight', {'uuid': uuid, 'notes': notes})

    def add_notes_or_create_highlight(self, notes: str, style_name_for_new_highlight: str = '') -> None:
        if not notes:
            return
        data = {
            'style': style_definition_for_name(style_name_for_new_highlight),
            'notes': notes,
        }
        self.web_view.generic_action('add-notes-or-create-highlight', data)
