#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

"""The main GUI"""

import errno
import gc
import os
import re
import sys
import textwrap
from collections import OrderedDict, deque
from functools import partial
from io import BytesIO
from queue import Empty, Queue
from typing import TYPE_CHECKING, Literal, cast, overload

import apsw
from qt.core import QAction, QApplication, QDialog, QDialogButtonBox, QEvent, QFont, QIcon, QMenu, QSystemTrayIcon, Qt, QTimer, QUrl, pyqtSignal

from calibre import detect_ncpus, force_unicode, prints, timed_print
from calibre.constants import DEBUG, __appname__, config_dir, filesystem_encoding, ismacos, iswindows
from calibre.customize import PluginInstallationType
from calibre.customize.ui import available_store_plugins, interface_actions
from calibre.db.legacy import LibraryDatabase
from calibre.gui2 import (
    Dispatcher,
    FunctionDispatcher,
    GetMetadata,
    config,
    error_dialog,
    gprefs,
    info_dialog,
    max_available_height,
    open_url,
    qapplication_or_fail,
    question_dialog,
    warning_dialog,
)
from calibre.gui2.auto_add import AutoAdder
from calibre.gui2.changes import handle_changes
from calibre.gui2.cover_flow import CoverFlowMixin
from calibre.gui2.device import DeviceMixin
from calibre.gui2.dialogs.ff_doc_editor import FFDocEditor
from calibre.gui2.dialogs.message_box import JobError
from calibre.gui2.ebook_download import EbookDownloadMixin
from calibre.gui2.email import EmailMixin
from calibre.gui2.extra_files_watcher import ExtraFilesWatcher
from calibre.gui2.init import LayoutMixin, LibraryViewMixin
from calibre.gui2.job_indicator import Pointer
from calibre.gui2.jobs import JobManager, JobsButton, JobsDialog
from calibre.gui2.keyboard import Manager
from calibre.gui2.layout import MainWindowMixin
from calibre.gui2.library.models import BooksModel, DeviceBooksModel
from calibre.gui2.listener import Listener
from calibre.gui2.main_window import MainWindow
from calibre.gui2.open_with import register_keyboard_shortcuts
from calibre.gui2.plugin_action_names import forget_removed_plugins, record_action_name
from calibre.gui2.proceed import ProceedQuestion
from calibre.gui2.search_box import SavedSearchBoxMixin, SearchBox2, SearchBoxMixin
from calibre.gui2.search_restriction_mixin import SearchRestrictionMixin
from calibre.gui2.tag_browser.ui import AlterTagBrowser, TagBrowserMixin
from calibre.gui2.update import UpdateMixin
from calibre.gui2.widgets import BusyCursor, ProgressIndicator
from calibre.library import current_library_name
from calibre.srv.library_broker import GuiLibraryBroker, db_matches
from calibre.utils.config import dynamic, prefs
from calibre.utils.ipc.pool import Pool
from calibre.utils.localization import _
from calibre.utils.resources import get_image_path as I
from calibre.utils.resources import get_path as P

if TYPE_CHECKING:
    import unittest
    from collections.abc import Callable, Iterable
    from optparse import Values
    from types import TracebackType

    from qt.core import QCloseEvent, QResizeEvent, QWidget

    from calibre.customize import InterfaceActionBase, StoreBase
    from calibre.devices.interface import BookList
    from calibre.gui2.actions import InterfaceAction
    from calibre.gui2.library.views import BooksView
    from calibre.gui2.store import StorePlugin
    from calibre.gui2.tag_browser.view import TagsView
    from calibre.srv.changes import ChangeEvent
    from calibre.utils.config import JSONConfig
    from calibre.utils.ipc.job import BaseJob


@overload
def get_gui(fail_if_absent: Literal[False] = False) -> Main | None: ...


@overload
def get_gui(fail_if_absent: Literal[True] = True) -> Main: ...


def get_gui(fail_if_absent: bool = False) -> Main | None:
    ans = getattr(get_gui, 'ans', None)
    if ans is None and fail_if_absent:
        raise RuntimeError('GUI object has not yet been created')
    return ans


def parse_calibre_url(url: str) -> tuple[str, tuple[str, ...], dict[str, list[str]]] | None:
    """Return the action, non-empty path components and query of a calibre://
    URL or None if it is not a calibre:// URL"""
    from urllib.parse import parse_qs, unquote, urlparse

    purl = urlparse(url)
    if purl.scheme != 'calibre':
        return None
    # The path must be split before decoding so that encoded slashes in path
    # components are preserved. The values in the query must be decoded only
    # once, otherwise encoded & and + characters in them are lost
    return purl.netloc, tuple(unquote(x) for x in purl.path.split('/') if x), parse_qs(purl.query)


class RequestQueue:
    """
    Run requests from outside calibre, such as calibre:// URLs, strictly one
    at a time and in order. A request can run a nested event loop, for example,
    to ask the user for confirmation, during which more requests can arrive.
    These have to wait for the current one to finish, otherwise they could
    change the library underneath it or show dialogs on top of its dialog.
    """

    def __init__(self, schedule: Callable[[Callable[[], None]], object]) -> None:
        # schedule must call the function passed to it from the event loop
        self.schedule = schedule
        self.pending: deque[tuple[Callable[[], object], object]] = deque()
        self.running = False
        self.current_key: object = None

    def add(self, func: Callable[[], object], key: object = None) -> None:
        """Add a request. If key is not None and is the same as the key of the
        request immediately before this one and that is not yet finished, the
        request is ignored, as happens when a link is double clicked."""
        previous_key = self.pending[-1][1] if self.pending else self.current_key
        if key is not None and key == previous_key:
            return
        self.pending.append((func, key))
        self.schedule(self.run_next)

    def continue_with(self, func: Callable[[], object]) -> None:
        "Run func in a future iteration of the event loop, but before all other pending requests"
        self.pending.appendleft((func, None))
        self.schedule(self.run_next)

    def clear(self) -> None:
        self.pending.clear()

    def run_next(self) -> None:
        if self.running or not self.pending:
            return
        func, self.current_key = self.pending.popleft()
        self.running = True
        try:
            func()
        finally:
            self.running = False
            self.current_key = None
            if self.pending:
                self.schedule(self.run_next)


def add_quick_start_guide(library_view: BooksView, refresh_cover_browser: Callable[[], object] | None = None) -> None:
    from calibre.ebooks.covers import calibre_cover2
    from calibre.ebooks.metadata.meta import get_metadata
    from calibre.ptempfile import PersistentTemporaryFile
    from calibre.utils.localization import canonicalize_lang, get_lang
    from calibre.utils.zipfile import safe_replace

    l = canonicalize_lang(get_lang()) or 'eng'
    gprefs['quick_start_guide_added'] = True
    imgbuf = BytesIO(calibre_cover2(_('Quick Start Guide'), ''))
    try:
        with open(P(f'quick_start/{l}.epub'), 'rb') as src:
            buf = BytesIO(src.read())
    except OSError as err:
        if err.errno != errno.ENOENT:
            raise
        with open(P('quick_start/eng.epub'), 'rb') as src:
            buf = BytesIO(src.read())
    safe_replace(buf, 'images/cover.jpg', imgbuf)
    buf.seek(0)
    mi = get_metadata(buf, 'epub')
    with PersistentTemporaryFile('.epub') as tmp:
        tmp.write(buf.getvalue())
    model = library_view.model()
    assert isinstance(model, BooksModel)
    assert model.db is not None
    model.db.add_books([tmp.name], ['epub'], [mi])
    os.remove(tmp.name)
    model.books_added(1)
    if refresh_cover_browser is not None:
        refresh_cover_browser()
    if model.rowCount() < 3:
        library_view.resizeColumnsToContents()


class Main(
    MainWindow,
    MainWindowMixin,
    DeviceMixin,
    EmailMixin,  # {{{
    TagBrowserMixin,
    CoverFlowMixin,
    LibraryViewMixin,
    SearchBoxMixin,
    SavedSearchBoxMixin,
    SearchRestrictionMixin,
    LayoutMixin,
    UpdateMixin,
    EbookDownloadMixin,
):
    "The main GUI"

    proceed_requested = pyqtSignal(object, object)
    book_converted = pyqtSignal(object, object)
    enter_key_pressed_in_book_list = pyqtSignal(object)  # used by action chains plugin
    event_in_db = pyqtSignal(object, object, object)  # (db, event_type, event_data)
    shutdown_started = pyqtSignal()
    shutdown_completed = pyqtSignal()
    shutting_down = False
    tags_view: TagsView
    alter_tb: AlterTagBrowser

    search: SearchBox2

    def __init__(self, opts: Values, parent: QWidget | None = None, gui_debug: str | None = None) -> None:
        MainWindow.__init__(self, opts, parent=parent, disable_automatic_gc=True)
        self.setVisible(False)
        if not ismacos:
            self.setWindowIcon(qapplication_or_fail().windowIcon())
        self.external_requests = RequestQueue(lambda func: QTimer.singleShot(0, func))
        self.extra_files_watcher = ExtraFilesWatcher(self)
        self.jobs_pointer = Pointer(self)
        self.proceed_requested.connect(self.do_proceed, type=Qt.ConnectionType.QueuedConnection)
        self.proceed_question = ProceedQuestion(self)
        self.job_error_dialog = JobError(self)
        self.keyboard = Manager(self)
        setattr(get_gui, 'ans', self)
        self.opts = opts
        self.device_connected = None
        self.gui_debug = gui_debug
        self.iactions = OrderedDict()
        # Actions
        for action in interface_actions():
            try:
                ac = self.init_iaction(action)
            except Exception:
                # Ignore errors in loading user supplied plugins
                import traceback

                try:
                    traceback.print_exc()
                except Exception:
                    if action.plugin_path:
                        print('Failed to load Interface Action plugin:', action.plugin_path, file=sys.stderr)
                if action.installation_type is PluginInstallationType.BUILTIN:
                    raise
                continue
            ac.plugin_path = action.plugin_path
            ac.interface_action_base_plugin = action
            record_action_name(action, ac.name)
            self.add_iaction(ac)
        forget_removed_plugins(self.iactions)
        self.load_store_plugins()

    def init_iaction(self, action: InterfaceActionBase) -> InterfaceAction:
        ac = action.load_actual_plugin(self)
        ac.plugin_path = action.plugin_path
        ac.interface_action_base_plugin = action
        ac.installation_type = action.installation_type
        action.actual_iaction_plugin_loaded = True
        return ac

    def add_iaction(self, ac: InterfaceAction) -> None:
        acmap = self.iactions
        if ac.name in acmap:
            if ac.priority >= acmap[ac.name].priority:
                acmap[ac.name] = ac
        else:
            acmap[ac.name] = ac

    def load_store_plugins(self) -> None:
        from calibre.gui2.store.loader import Stores

        self.istores = Stores()
        for store in available_store_plugins():
            try:
                st = self.init_istore(store)
                self.add_istore(st)
            except Exception:
                # Ignore errors in loading user supplied plugins
                import traceback

                traceback.print_exc()
                if store.installation_type is PluginInstallationType.BUILTIN:
                    raise
                continue
        self.istores.builtins_loaded()

    def init_istore(self, store: StoreBase) -> StorePlugin:
        st = store.load_actual_plugin(self)
        st.plugin_path = store.plugin_path
        st.installation_type = store.installation_type
        st.base_plugin = store
        store.actual_istore_plugin_loaded = True
        return st

    def add_istore(self, st: StorePlugin) -> None:
        stmap = self.istores
        if st.name in stmap:
            existing = stmap[st.name].base_plugin
            assert st.base_plugin is not None and existing is not None
            if st.base_plugin.priority >= existing.priority:
                stmap[st.name] = st
        else:
            stmap[st.name] = st

    def add_db_listener(self, callback: Callable[..., object]) -> None:
        self.library_broker.start_listening_for_db_events()
        self.event_in_db.connect(callback)

    def remove_db_listener(self, callback: Callable[..., object]) -> None:
        self.event_in_db.disconnect(callback)

    def initialize(self, library_path: str, db: LibraryDatabase, actions: tuple[QAction, ...], show_gui: bool = True) -> None:
        opts = self.opts
        self.preferences_action, self.quit_action = actions
        self.library_path = library_path
        self.library_broker = GuiLibraryBroker(db)
        self.content_server = None
        self.server_change_notification_timer = t = QTimer(self)
        self.server_changes: Queue[tuple[str, ChangeEvent]] = Queue()
        t.setInterval(1000), t.timeout.connect(self.handle_changes_from_server_debounced), t.setSingleShot(True)
        self._spare_pool = None
        self.must_restart_before_config = False

        for ac in self.iactions.values():
            try:
                ac.do_genesis()
            except Exception:
                # Ignore errors in third party plugins
                import traceback

                traceback.print_exc()
                if getattr(ac, 'installation_type', None) is PluginInstallationType.BUILTIN:
                    raise
        self.donate_action = QAction(QIcon.ic('donate.png'), _('&Donate to support calibre'), self)
        for st in self.istores.values():
            st.do_genesis()
        MainWindowMixin.init_main_window_mixin(self)

        # Jobs Button {{{
        self.job_manager = JobManager()
        self.jobs_dialog = JobsDialog(self, self.job_manager)
        self.jobs_button = JobsButton(parent=self)
        self.jobs_button.initialize(self.jobs_dialog, self.job_manager)
        self.job_manager.job_done.connect(self._jobs_auto_close)
        # }}}

        LayoutMixin.init_layout_mixin(self)
        DeviceMixin.init_device_mixin(self)

        self.progress_indicator = ProgressIndicator(self)
        self.progress_indicator.current_pos = (0, 20)
        self.verbose = opts.verbose
        self.get_metadata = GetMetadata()
        self.upload_memory = {}
        self.metadata_dialogs = []
        self.default_thumbnail = None
        self.tb_wrapper = textwrap.TextWrapper(width=40)
        self.viewers = deque()
        self.system_tray_icon = None
        do_systray = config['systray_icon'] or opts.start_in_tray
        if do_systray and QSystemTrayIcon.isSystemTrayAvailable():
            self.system_tray_icon = QSystemTrayIcon(self)
            self.system_tray_icon.setIcon(QIcon(I('lt.png', allow_user_override=False)))
            if not (iswindows or ismacos):
                self.system_tray_icon.setIcon(QIcon.fromTheme('calibre-tray', self.system_tray_icon.icon()))
            self.system_tray_icon.setToolTip(self.jobs_button.tray_tooltip())
            self.system_tray_icon.setVisible(True)
            self.jobs_button.tray_tooltip_updated.connect(self.system_tray_icon.setToolTip)
        elif do_systray:
            prints(
                'Failed to create system tray icon, your desktop environment probably'
                ' does not support the StatusNotifier spec https://www.freedesktop.org/wiki/Specifications/StatusNotifierItem/',
                file=sys.stderr,
                flush=True,
            )
        self.system_tray_menu = QMenu(self)
        self.toggle_to_tray_action = self.system_tray_menu.addAction(QIcon.ic('page.png'), '')
        assert self.toggle_to_tray_action is not None
        self.toggle_to_tray_action.triggered.connect(self.system_tray_icon_activated)
        self.system_tray_menu.addAction(self.donate_action)
        self.eject_action = self.system_tray_menu.addAction(QIcon.ic('eject.png'), _('&Eject connected device'))
        assert self.eject_action is not None
        self.eject_action.setEnabled(False)
        self.addAction(self.quit_action)
        self.system_tray_menu.addAction(self.iactions['Restart'].menuless_qaction)
        self.system_tray_menu.addAction(self.quit_action)
        self.keyboard.register_shortcut('quit calibre', _('Quit calibre'), default_keys=('Ctrl+Q',), action=self.quit_action)
        if self.system_tray_icon is not None:
            self.system_tray_icon.setContextMenu(self.system_tray_menu)
            self.system_tray_icon.activated.connect(self.system_tray_icon_activated)
        self.quit_action.triggered[bool].connect(self.quit)
        self.donate_action.triggered[bool].connect(self.donate)
        self.minimize_action = QAction(_('Minimize the calibre window'), self)
        self.addAction(self.minimize_action)
        self.keyboard.register_shortcut('minimize calibre', self.minimize_action.text(), default_keys=(), action=self.minimize_action)
        self.minimize_action.triggered.connect(self.showMinimized)

        self.esc_action = QAction(self)
        self.addAction(self.esc_action)
        self.keyboard.register_shortcut('clear current search', _('Clear the current search'), default_keys=('Esc',), action=self.esc_action)
        self.esc_action.triggered.connect(self.esc)

        self.shift_esc_action = QAction(self)
        self.addAction(self.shift_esc_action)
        self.keyboard.register_shortcut('focus book list', _('Focus the book list'), default_keys=('Shift+Esc',), action=self.shift_esc_action)
        self.shift_esc_action.triggered.connect(self.shift_esc)

        self.ctrl_esc_action = QAction(self)
        self.addAction(self.ctrl_esc_action)
        self.keyboard.register_shortcut(
            'clear virtual library',
            _('Clear the Virtual library'),
            default_keys=('Ctrl+Esc',),
            group=_('Virtual library'),
            action=self.ctrl_esc_action,
        )
        self.ctrl_esc_action.triggered.connect(self.ctrl_esc)

        self.alt_esc_action = QAction(self)
        self.addAction(self.alt_esc_action)
        self.keyboard.register_shortcut(
            'clear additional restriction',
            _('Clear the additional restriction'),
            default_keys=('Alt+Esc',),
            action=self.alt_esc_action,
        )
        self.alt_esc_action.triggered.connect(self.clear_additional_restriction)

        self.ff_doc_editor_action = QAction(self)
        self.addAction(self.ff_doc_editor_action)
        self.keyboard.register_shortcut(
            'open ff document editor',
            _('Open the template documentation editor'),
            default_keys=(''),
            action=self.ff_doc_editor_action,
        )
        self.ff_doc_editor_action.triggered.connect(self.open_ff_doc_editor)

        # ###################### Start spare job server ########################
        QTimer.singleShot(1000, self.create_spare_pool)

        # ###################### Location Manager ########################
        self.location_manager.location_selected.connect(self.location_selected)
        self.location_manager.unmount_device.connect(self.device_manager.umount_device)
        self.location_manager.configure_device.connect(self.configure_connected_device)
        self.location_manager.update_device_metadata.connect(self.update_metadata_on_device)
        eject_action = self.eject_action
        assert eject_action is not None
        eject_action.triggered.connect(self.device_manager.umount_device)

        # ################### Update notification ###################
        UpdateMixin.init_update_mixin(self, opts)

        # ###################### Search boxes ########################
        SearchRestrictionMixin.init_search_restriction_mixin(self)
        SavedSearchBoxMixin.init_saved_seach_box_mixin(self)

        # ###################### Library view ########################
        LibraryViewMixin.init_library_view_mixin(self, db)
        SearchBoxMixin.init_search_box_mixin(self)  # Requires current_db

        lv_model = self.library_view.model()
        assert lv_model is not None
        assert isinstance(lv_model, BooksModel)
        lv_model.count_changed_signal.connect(self.iactions['Choose Library'].count_changed)
        if not gprefs.get('quick_start_guide_added', False):
            try:
                add_quick_start_guide(self.library_view)
            except Exception:
                import traceback

                traceback.print_exc()
        for view in ('library', 'memory', 'card_a', 'card_b'):
            v = getattr(self, f'{view}_view')
            v.selectionModel().selectionChanged.connect(self.update_status_bar)
            v.model().count_changed_signal.connect(self.update_status_bar)

        lv_model.count_changed()
        self.bars_manager.database_changed(lv_model.db)
        lv_model.database_changed.connect(self.bars_manager.database_changed, type=Qt.ConnectionType.QueuedConnection)

        # ########################## Tags Browser ##############################
        TagBrowserMixin.init_tag_browser_mixin(self, db)
        lv_model.database_changed.connect(self.populate_tb_manage_menu, type=Qt.ConnectionType.QueuedConnection)

        # ######################## Search Restriction ##########################
        if db.new_api.pref('virtual_lib_on_startup'):
            self.apply_virtual_library(cast('str', db.new_api.pref('virtual_lib_on_startup')))
        self.rebuild_vl_tabs()

        # ########################## Cover Flow ################################

        CoverFlowMixin.__init__(self)

        self._calculated_available_height = min(max_available_height() - 15, self.height())
        self.resize(self.width(), self._calculated_available_height)

        self.build_context_menus()

        for ac in self.iactions.values():
            try:
                ac.gui_layout_complete()
            except Exception:
                import traceback

                traceback.print_exc()
                if ac.installation_type is PluginInstallationType.BUILTIN:
                    raise

        if config['autolaunch_server']:
            self.start_content_server()
        do_hide_windows = False
        if self.system_tray_icon is not None and self.system_tray_icon.isVisible() and opts.start_in_tray:
            do_hide_windows = True
            show_gui = False
            setattr(self, '__systray_minimized', True)
        if do_hide_windows:
            self.hide_windows()
        self.layout_container.relayout()
        QTimer.singleShot(0, self.post_initialize_actions)
        self.read_settings()

        self.finalize_layout()
        self.bars_manager.start_animation()
        self.set_window_title()

        if show_gui:
            timed_print('GUI main window shown')
            self.show()

        for ac in self.iactions.values():
            try:
                ac.initialization_complete()
            except Exception:
                import traceback

                traceback.print_exc()
                if ac.installation_type is PluginInstallationType.BUILTIN:
                    raise
        self.set_current_library_information(current_library_name() or '', db.library_id, db.field_metadata)

        register_keyboard_shortcuts()
        self.keyboard.finalize()
        self.auto_adder = AutoAdder(gprefs['auto_add_path'], self)

        self.listener = Listener(parent=self)
        self.listener.message_received.connect(self.message_from_another_instance)

        qapplication_or_fail().shutdown_signal_received.connect(self.quit)
        if show_gui and self.gui_debug is not None:
            QTimer.singleShot(10, self.show_gui_debug_msg)

        self.iactions['Connect Share'].check_smartdevice_menus()
        QTimer.singleShot(100, self.update_toggle_to_tray_action)

    def post_initialize_actions(self) -> None:
        # Various post-initialization actions after an event loop tick
        if self.layout_container.is_visible.quick_view or self.iactions['Quickview'].needs_show_on_startup():
            self.iactions['Quickview'].show_on_startup()
        self.listener.start_listening()
        self.start_smartdevice()
        # Collect cycles now
        gc.collect()
        self.focus_library_view()

    def show_gui_debug_msg(self) -> None:
        info_dialog(
            self,
            _('Debug mode'),
            '<p>'
            + _(
                'You have started calibre in debug mode. After you '
                'quit calibre, the debug log will be available in '
                'the file: %s<p>The '
                'log will be displayed automatically.'
            )
            % self.gui_debug,
            show=True,
        )

    def esc(self, *args: object) -> None:
        self.search.clear()

    def open_ff_doc_editor(self) -> None:
        FFDocEditor(False).exec()

    def focus_current_view(self) -> None:
        view = self.current_view()
        if view is self.library_view:
            self.focus_library_view()
        else:
            assert view is not None
            view.setFocus(Qt.FocusReason.OtherFocusReason)

    shift_esc = focus_current_view

    def focus_library_view(self) -> None:
        self.library_view.alternate_views.current_view.setFocus(Qt.FocusReason.OtherFocusReason)

    def ctrl_esc(self) -> None:
        self.apply_virtual_library()
        self.focus_current_view()

    def start_smartdevice(self) -> None:
        message = None
        if self.device_manager.get_option('smartdevice', 'autostart'):
            timed_print('Starting the smartdevice driver')
            with BusyCursor():
                try:
                    message = self.device_manager.start_plugin('smartdevice')
                    timed_print('Finished starting smartdevice')
                except Exception as e:
                    message = str(e)
                    timed_print(f'Starting smartdevice driver failed: {message}')
                    import traceback

                    traceback.print_exc()
        if message:
            if not self.device_manager.is_running('Wireless Devices'):
                error_dialog(
                    self,
                    _('Problem starting the wireless device'),
                    _('The wireless device driver had problems starting. It said "%s"') % message,
                    show=True,
                )
        self.iactions['Connect Share'].set_smartdevice_action_state()

    def start_content_server(self, check_started: bool = True) -> None:
        from calibre.srv.embedded import Server

        if not gprefs.get('server3_warning_done', False):
            gprefs.set('server3_warning_done', True)
            if os.path.exists(os.path.join(config_dir, 'server.py')):
                try:
                    os.remove(os.path.join(config_dir, 'server.py'))
                except OSError:
                    pass
                warning_dialog(
                    self,
                    _('Content server changed!'),
                    _(
                        'calibre 3 comes with a completely re-written Content server.'
                        ' As such any custom configuration you have for the content'
                        ' server no longer applies. You should check and refresh your'
                        ' settings in Preferences->Sharing->Sharing over the net'
                    ),
                    show=True,
                )
        self.content_server = Server(self.library_broker, Dispatcher(self.handle_changes_from_server))
        self.content_server.state_callback = Dispatcher(self.iactions['Connect Share'].content_server_state_changed)
        if check_started:
            self.content_server.start_failure_callback = Dispatcher(self.content_server_start_failed)
        self.content_server.start()

    def handle_changes_from_server(self, library_path: str, change_event: ChangeEvent) -> None:
        if DEBUG:
            prints(f'Received server change event: {change_event} for {library_path}')
        if self.library_broker.is_gui_library(library_path):
            self.server_changes.put((library_path, change_event))
            self.server_change_notification_timer.start()

    def handle_changes_from_server_debounced(self) -> None:
        if self.shutting_down:
            return
        changes = []
        while True:
            try:
                library_path, change_event = self.server_changes.get_nowait()
            except Empty:
                break
            if self.library_broker.is_gui_library(library_path):
                changes.append(change_event)
        if changes:
            handle_changes(changes, self)

    def content_server_start_failed(self, msg: str) -> None:
        self.content_server = None
        error_dialog(
            self,
            _('Failed to start Content server'),
            _('Could not start the Content server. Error:\n\n%s') % msg,
            show=True,
        )

    def resizeEvent(self, a0: QResizeEvent | None) -> None:
        MainWindow.resizeEvent(self, a0)
        self.search.setMaximumWidth(self.width() - 150)

    def create_spare_pool(self, *args: object) -> None:
        if self._spare_pool is None:
            num = min(detect_ncpus(), config['worker_limit'] // 2)
            self._spare_pool = Pool(max_workers=num, name='GUIPool')

    def spare_pool(self) -> Pool | None:
        ans, self._spare_pool = self._spare_pool, None
        QTimer.singleShot(1000, self.create_spare_pool)
        return ans

    def do_proceed(self, func: Callable[[object], object] | None, payload: object) -> None:
        if callable(func):
            func(payload)

    def no_op(self, *args: object) -> None:
        pass

    def system_tray_icon_activated(self, r: QSystemTrayIcon.ActivationReason | bool = False) -> None:
        if r in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.MiddleClick, False):
            if self.isVisible():
                if self.isMinimized():
                    self.showNormal()
                else:
                    self.hide_windows()
            else:
                self.show_windows()
                if self.isMinimized():
                    self.showNormal()

    @property
    def is_minimized_to_tray(self) -> bool:
        return getattr(self, '__systray_minimized', False)

    def ask_a_yes_no_question(
        self,
        title: str,
        msg: str,
        det_msg: str = '',
        show_copy_button: bool = False,
        ans_when_user_unavailable: bool = True,
        skip_dialog_name: str | None = None,
        skipped_value: bool = True,
    ) -> bool:
        if self.is_minimized_to_tray:
            return ans_when_user_unavailable
        return question_dialog(
            self,
            title,
            msg,
            det_msg=det_msg,
            show_copy_button=show_copy_button,
            skip_dialog_name=skip_dialog_name,
            skip_dialog_skipped_value=skipped_value,
        )

    def update_toggle_to_tray_action(self, *args: object) -> None:
        if hasattr(self, 'toggle_to_tray_action'):
            toggle_to_tray_action = self.toggle_to_tray_action
            assert toggle_to_tray_action is not None
            toggle_to_tray_action.setText(_('Hide main window') if self.isVisible() else _('Show main window'))

    def hide_windows(self) -> None:
        for window in QApplication.topLevelWidgets():
            if isinstance(window, (MainWindow, QDialog)) and window.isVisible():
                window.hide()
                setattr(window, '__systray_minimized', True)
        self.update_toggle_to_tray_action()

    def show_windows(self, *args: object) -> None:
        for window in QApplication.topLevelWidgets():
            if getattr(window, '__systray_minimized', False):
                window.show()
                setattr(window, '__systray_minimized', False)
        self.update_toggle_to_tray_action()

    def changeEvent(self, a0: QEvent | None) -> None:
        # Handle bug in Qt 6 that causes the window to be shown as blank if it was first
        # maximized and then closed to system tray, when remote desktop is
        # reconnected: https://bugreports.qt.io/browse/QTBUG-124177
        if (
            iswindows
            and a0 is not None
            and a0.type() == QEvent.Type.ActivationChange
            and self.is_minimized_to_tray
            and self.isMaximized()
            and self.isActiveWindow()
            and not self.isVisible()
        ):
            QTimer.singleShot(0, self.show_windows)
        return super().changeEvent(a0)

    def test_server(self, *args: object) -> None:
        if self.content_server is not None and self.content_server.exception is not None:
            error_dialog(self, _('Failed to start Content server'), str(self.content_server.exception)).exec()

    @property
    def current_db(self) -> LibraryDatabase:
        db = self.library_view._model.db
        assert db is not None
        return db

    def refresh_all(self) -> None:
        m = self.library_view.model()
        assert isinstance(m, BooksModel)
        self.current_db.data.refresh(clear_caches=False, do_search=False)
        self.saved_searches_changed(recount=False)
        m.resort()
        m.research()
        self.tags_view.recount()

    def handle_cli_args(self, args: str | Iterable[str]) -> None:
        from urllib.parse import unquote, urlparse

        from calibre.gui2.main import ADD_AND_DELETE_PREFIX
        from calibre.ptempfile import is_in_system_tempdir
        from calibre.utils.safe_atexit import remove_file_atexit

        if isinstance(args, str):
            args = [args]
        files, urls, temp_files = [], [], []
        for p in args:
            if p.startswith(ADD_AND_DELETE_PREFIX):
                # A temporary book file that is ours to delete once it has been
                # added, see calibre.gui2.main.args_for_add_and_delete()
                a = os.path.abspath(p[len(ADD_AND_DELETE_PREFIX) :])
                if is_in_system_tempdir(a) and os.path.isfile(a) and os.access(a, os.R_OK):
                    files.append(a), temp_files.append(a)
                    # Ensure the file is not left behind even if adding it
                    # fails or this calibre is closed before it is done
                    remove_file_atexit(a)
                else:
                    prints(f'Not adding {a!r} as it is not a readable file in the temporary folder of the system', file=sys.stderr)
            elif p.startswith('calibre://'):
                try:
                    if (parsed := parse_calibre_url(p)) is not None:
                        urls.append(parsed)
                except Exception:
                    prints('Ignoring malformed URL:', p, file=sys.stderr)
                    continue
            elif p.startswith('file://'):
                try:
                    purl = urlparse(p)
                    if purl.scheme == 'file':
                        path = unquote(purl.path)
                        a = os.path.abspath(path)
                        if not os.path.isdir(a) and os.access(a, os.R_OK):
                            files.append(a)
                except Exception:
                    prints('Ignoring malformed URL:', p, file=sys.stderr)
                    continue
            else:
                a = os.path.abspath(p)
                if not os.path.isdir(a) and os.access(a, os.R_OK):
                    files.append(a)
        if files or urls:

            def doit() -> None:
                for url in urls:
                    self.external_requests.add(partial(self.handle_url_action, *url), key=url)
                if files:
                    self.external_requests.add(partial(self.iactions['Add Books'].add_filesystem_book, files, delete_after_add=tuple(temp_files)))

            QTimer.singleShot(10, doit)

    def handle_url_action(self, action: str, parts: tuple[str, ...], query: dict[str, list[str]]) -> None:
        def decode_library_id(x: str) -> str:
            if x == '_':
                return getattr(self.current_db.new_api, 'server_library_id', None) or '_'
            if x.startswith('_hex_-'):
                return bytes.fromhex(x[6:]).decode('utf-8')
            return x

        def get_virtual_library(query: dict[str, list[str]]) -> str | None:
            vl: str | None = None
            if evl := query.get('encoded_virtual_library'):
                vl = bytes.fromhex(evl[0]).decode('utf-8')
            elif pvl := query.get('virtual_library'):
                vl = pvl[0]
            if vl == '-':
                vl = None
            return vl

        if action == 'switch-library':
            library_id = decode_library_id(parts[-1] if parts else '')
            library_path = self.library_broker.path_for_library_id(library_id)
            if library_path is None:
                prints('Ignoring unknown library id', library_id, file=sys.stderr)
                return
            if not db_matches(self.current_db, library_id, library_path):
                self.library_moved(library_path)
        elif action == 'switch-library-by-path':
            library_path = decode_library_id(parts[-1] if parts else '')
            if os.path.isdir(library_path) and not db_matches(self.current_db, library_path, library_path):
                self.library_moved(library_path)
        elif action == 'book-details':
            if len(parts) != 2:
                return
            library_id, book_id = parts
            library_id = decode_library_id(library_id)
            library_path = self.library_broker.path_for_library_id(library_id)
            if library_path is None:
                prints('Ignoring unknown library id', library_id, file=sys.stderr)
                return
            try:
                book_id = int(book_id)
            except Exception:
                prints('Ignoring invalid book id', book_id, file=sys.stderr)
                return
            details = self.iactions['Show Book Details']
            details.show_book_info(library_id=library_id, library_path=library_path, book_id=book_id)
        elif action == 'show-note':
            if len(parts) != 3:
                return
            library_id, field, itemx = parts
            library_id = decode_library_id(library_id)
            library_path = self.library_broker.path_for_library_id(library_id)
            if library_path is None:
                prints('Ignoring unknown library id', library_id, file=sys.stderr)
                return
            if field.startswith('_'):
                field = '#' + field[1:]
            item_id = item_val = None
            if itemx.startswith('id_'):
                try:
                    item_id = int(itemx[3:])
                except Exception:
                    prints('Ignoring invalid item id', itemx, file=sys.stderr)
                    return
            elif itemx.startswith('hex_'):
                try:
                    item_val = bytes.fromhex(itemx[4:]).decode('utf-8')
                except Exception:
                    prints('Ignoring invalid item hexval', itemx, file=sys.stderr)
                    return
            elif itemx.startswith('val_'):
                item_val = itemx[4:]
            else:
                prints('Ignoring invalid item hexval', itemx, file=sys.stderr)

            def doit() -> None:
                nonlocal item_id, item_val
                db = self.current_db.new_api
                if item_id is None:
                    item_id = db.get_item_id(field, item_val)  # ty: ignore[invalid-argument-type]
                    if item_id is None:
                        prints('The item named:', item_val, 'was not found', file=sys.stderr)
                        return
                if db.notes_for(field, item_id):
                    from calibre.gui2.dialogs.show_category_note import ShowNoteDialog

                    ShowNoteDialog(field, item_id, db, parent=self).show()
                else:
                    prints(f'No notes available for {field}:{itemx}', file=sys.stderr)

            self.perform_url_action(library_id, library_path, doit)
        elif action == 'show-book':
            if len(parts) != 2:
                return
            library_id, book_id = parts
            library_id = decode_library_id(library_id)
            try:
                book_id = int(book_id)
            except Exception:
                prints('Ignoring invalid book id', book_id, file=sys.stderr)
                return
            library_path = self.library_broker.path_for_library_id(library_id)
            if library_path is None:
                return
            vl = get_virtual_library(query)

            def doit() -> None:
                assert isinstance(book_id, int)  # converted above, but closures lose the narrowing
                # To maintain compatibility, don't change the VL if it isn't specified.
                if vl is not None and vl != '_':
                    self.apply_virtual_library(vl)
                rows = self.library_view.select_rows((book_id,))
                if not rows:
                    self.search.set_search_string('')
                    rows = self.library_view.select_rows((book_id,))
                db = self.current_db
                if not rows and (db.data.get_base_restriction_name() or db.data.get_search_restriction_name()):
                    self.apply_virtual_library()
                    self.apply_named_search_restriction()
                    self.library_view.select_rows((book_id,))

            self.perform_url_action(library_id, library_path, doit)
        elif action == 'view-book':
            if len(parts) != 3:
                return
            library_id, book_id, fmt = parts
            library_id = decode_library_id(library_id)
            try:
                book_id = int(book_id)
            except Exception:
                prints('Ignoring invalid book id', book_id, file=sys.stderr)
                return
            library_path = self.library_broker.path_for_library_id(library_id)
            if library_path is None:
                return
            view = self.iactions['View']

            def doit() -> None:
                at = query.get('open_at') or None
                if at:
                    at = at[0]
                view.view_format_by_id(book_id, fmt.upper(), open_at=at)

            self.perform_url_action(library_id, library_path, doit)
        elif action == 'search':
            if len(parts) != 1:
                return
            library_id = decode_library_id(parts[0])
            library_path = self.library_broker.path_for_library_id(library_id)
            if library_path is None:
                return
            sq = ''
            if eq := query.get('eq'):
                sq = bytes.fromhex(eq[0]).decode('utf-8')
            elif q := query.get('q'):
                sq = q[0]
            sq = sq or ''
            vl = get_virtual_library(query)

            def doit() -> None:
                # This must be done after switching to the library as saved
                # searches and grouped search terms are specific to a library
                if not self.confirm_search_from_url(sq):
                    return
                # The confirmation runs an event loop, so check that things
                # have not changed in the meantime
                if self.shutting_down or not db_matches(self.current_db, library_id, library_path):
                    return
                if vl != '_':
                    self.apply_virtual_library(vl)
                self.search.set_search_string(sq)

            self.perform_url_action(library_id, library_path, doit)

    def confirm_search_from_url(self, query: str) -> bool:
        """
        Return True if it is OK to run the search query from a calibre:// URL.
        Such URLs can come from anywhere, for example, web pages, and searches
        that use templates can run arbitrary code, so ask the user about them.
        """
        from calibre.gui2.dialogs.message_box import MessageBox
        from calibre.utils.search_query_parser import ParseException

        if not query.strip():
            return True
        try:
            if not self.current_db.new_api.search_uses_templates(query):
                return True
        except ParseException as e:
            # The query cannot be checked, and part of it could still be
            # evaluated before the error is hit, so do not run it
            error_dialog(self, _('Invalid search'), _('The search in the link that was opened is not valid'), det_msg=str(e.msg), show=True)
            return False
        d = MessageBox(
            MessageBox.QUESTION,
            _('Run search from link?'),
            _(
                'A link is trying to run the search shown below. The search uses a template, which'
                ' can <b>run arbitrary code on your computer</b>. Only allow it if you trust the'
                ' source of the link and understand what the search does.'
            ),
            parent=self,
            show_copy_button=False,
            default_yes=False,
            q_icon='dialog_warning.png',
            yes_text=_('&Run the search'),
            no_text=_('&Cancel'),
        )
        # The query is untrusted. Do not pass it to MessageBox as that displays
        # text that looks like HTML as HTML, which can be used to disguise it.
        d.det_msg.setPlainText(query)
        d.det_msg.setVisible(True)
        d.do_resize()
        return d.exec() == QDialog.DialogCode.Accepted

    def perform_url_action(self, library_id: str, library_path: str, func: Callable[[], object]) -> None:
        if db_matches(self.current_db, library_id, library_path):
            func()
            return

        def after_library_change() -> None:
            # Changing the library can fail or be canceled
            if not self.shutting_down and db_matches(self.current_db, library_id, library_path):
                func()

        self.library_moved(library_path)
        self.external_requests.continue_with(after_library_change)

    def message_from_another_instance(self, msg: str | bytes) -> None:
        if isinstance(msg, bytes):
            msg = msg.decode('utf-8', 'replace')
        if msg.startswith('launched:'):
            import json

            try:
                argv = json.loads(msg[len('launched:') :])
            except ValueError:
                prints(f'Failed to decode message from other instance: {msg!r}')
                if DEBUG:
                    error_dialog(
                        self,
                        'Invalid message',
                        'Received an invalid message from other calibre instance. Do you have multiple versions of calibre installed?',
                        det_msg=f'Invalid msg: {msg!r}',
                        show=True,
                    )
                argv = ()
            if isinstance(argv, (list, tuple)) and len(argv) > 1:
                self.handle_cli_args(argv[1:])
            self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized | Qt.WindowState.WindowActive)
            self.show_windows()
            self.raise_and_focus()
            self.activateWindow()
        elif msg.startswith('shutdown:'):
            self.quit(confirm_quit=False)
        elif msg.startswith('save-annotations:'):
            from calibre.gui2.viewer.integration import save_annotations_in_gui

            try:
                library_id, book_id = save_annotations_in_gui(self.library_broker, msg[len('save-annotations:') :])
                if library_id:
                    if self.current_db.new_api.library_id == library_id:
                        lv = self.library_view
                        current_row = -1
                        if lv.current_id == book_id:
                            current_row = lv.currentIndex().row()
                        lv_m = self.library_view.model()
                        assert lv_m is not None
                        assert isinstance(lv_m, BooksModel)
                        lv_m.refresh_ids((book_id,), current_row)
                else:
                    print('Failed to update annotations for book from viewer, book or library not found.', file=sys.stderr)
            except Exception:
                import traceback

                traceback.print_exc()
                error_dialog(
                    self,
                    _('Failed to update annotations'),
                    _('Failed to update annotations in the database for the book being currently viewed.'),
                    det_msg=traceback.format_exc(),
                    show=True,
                )
        elif msg.startswith('save-book-storage:'):
            from calibre.gui2.viewer.integration import save_book_storage_in_gui

            try:
                if not save_book_storage_in_gui(self.library_broker, msg[len('save-book-storage:') :]):
                    print('Failed to update book storage for book from viewer, book or library not found.', file=sys.stderr)
            except Exception:
                import traceback

                traceback.print_exc()
        elif msg.startswith('bookedited:'):
            parts = msg.split(':')[1:]
            try:
                book_id, fmt, library_id = parts[:3]
                book_id = int(book_id)
                m = self.library_view.model()
                assert isinstance(m, BooksModel)
                db = self.current_db.new_api
                if db.library_id == library_id and db.has_id(book_id):
                    db.format_metadata(book_id, fmt, allow_cache=False, update_db=True)
                    db.reindex_fts_book(book_id, fmt)
                    db.update_last_modified((book_id,))
                    db.queue_pages_scan(book_id)
                    m.refresh_ids((book_id,))
                    db.event_dispatcher(db.EventType.book_edited, book_id, fmt)
            except Exception:
                import traceback

                traceback.print_exc()
        elif msg.startswith('web-store:'):
            import json

            try:
                data = json.loads(msg[len('web-store:') :])
            except ValueError:
                prints(f'Failed to decode message from other instance: {msg!r}')
            path = data['path']
            if data['tags']:
                before = self.current_db.new_api.all_book_ids()
            self.iactions['Add Books'].add_filesystem_book([path], allow_device=False)
            if data['tags']:
                db = self.current_db.new_api
                after = self.current_db.new_api.all_book_ids()
                for book_id in after - before:
                    tags = list(db.field_for('tags', book_id))
                    tags += list(data['tags'])
                    self.current_db.new_api.set_field('tags', {book_id: tags})
        else:
            prints(f'Ignoring unknown message from other instance: {msg[:20]!r}')

    def current_view(self) -> BooksView | None:
        """Convenience method that returns the currently visible view"""
        try:
            idx = self.stack.currentIndex()
        except AttributeError:
            return None  # happens during startup
        if idx == 0:
            return self.library_view
        if idx == 1:
            return self.memory_view
        if idx == 2:
            return self.card_a_view
        if idx == 3:
            return self.card_b_view

    def show_library_view(self) -> None:
        self.location_manager.library_action.trigger()

    def booklists(self) -> tuple[BookList, BookList, BookList]:
        mem_model = self.memory_view.model()
        assert mem_model is not None
        assert isinstance(mem_model, DeviceBooksModel)
        card_a_model = self.card_a_view.model()
        assert card_a_model is not None
        assert isinstance(card_a_model, DeviceBooksModel)
        card_b_model = self.card_b_view.model()
        assert card_b_model is not None
        assert isinstance(card_b_model, DeviceBooksModel)
        return mem_model.db, card_a_model.db, card_b_model.db

    def library_moved(self, newloc: str | None, copy_structure: bool = False, allow_rebuild: bool = False) -> None:
        if newloc is None:
            return
        with self.library_broker:
            default_prefs = None
            try:
                _lv_model = self.library_view.model()
                assert isinstance(_lv_model, BooksModel)
                olddb = _lv_model.db
                assert olddb is not None
                if copy_structure:
                    default_prefs = dict(olddb.prefs)
            except Exception:
                olddb = None
            if copy_structure and olddb is not None and default_prefs is not None:
                default_prefs['field_metadata'] = olddb.new_api.field_metadata.all_metadata()
            db = self.library_broker.prepare_for_gui_library_change(newloc)
            if db is None:
                try:
                    db = LibraryDatabase(newloc, default_prefs=default_prefs)
                except apsw.BusyError:
                    if not allow_rebuild:
                        raise
                    import traceback

                    error_dialog(
                        self,
                        _('Library is locked'),
                        _('The library database at %s is locked by another program. Close that program and try again.')
                        % force_unicode(newloc, filesystem_encoding),
                        det_msg=traceback.format_exc(),
                        show=True,
                    )
                    return
                except apsw.Error:
                    if not allow_rebuild:
                        raise
                    import traceback

                    repair = question_dialog(
                        self,
                        _('Corrupted database'),
                        _(
                            'The library database at %s appears to be corrupted. Do '
                            'you want calibre to try and rebuild it automatically? '
                            'The rebuild may not be completely successful.'
                        )
                        % force_unicode(newloc, filesystem_encoding),
                        det_msg=traceback.format_exc(),
                    )
                    if repair:
                        from calibre.gui2.dialogs.restore_library import repair_library_at

                        if repair_library_at(newloc, parent=self):
                            db = LibraryDatabase(newloc, default_prefs=default_prefs)
                        else:
                            return
                    else:
                        return
            self._save_tb_state(gprefs)
            for action in self.iactions.values():
                try:
                    action.library_about_to_change(olddb, db)
                except Exception:
                    import traceback

                    traceback.print_exc()
            self.library_path = newloc
            self.extra_files_watcher.clear()
            prefs['library_path'] = self.library_path
            self.book_on_device(None, reset=True)
            db.set_book_on_device_func(self.book_on_device)
            self.library_view.set_database(db)
            self.tags_view.set_database(db, self.alter_tb)
            lv_model = self.library_view.model()
            assert lv_model is not None
            assert isinstance(lv_model, BooksModel)
            lv_model.set_book_on_device_func(self.book_on_device)
            self.status_bar.clear_message()
            self.search.clear()
            self.book_details.reset_info()
            # lv_model.count_changed()
            db = lv_model.db
            assert db is not None
            self.iactions['Choose Library'].count_changed(db.count())
            self.set_window_title()
            self.apply_named_search_restriction('')  # reset restriction to null
            self.saved_searches_changed(recount=False)  # reload the search restrictions combo box
            if vl := db.new_api.pref('virtual_lib_on_startup'):
                self.apply_virtual_library(str(vl))
            self.rebuild_vl_tabs()
            self._restore_tb_expansion_state()  # Do this before plugins library_changed()
            for action in self.iactions.values():
                try:
                    action.library_changed(db)
                except Exception:
                    import traceback

                    traceback.print_exc()
            self.library_broker.gui_library_changed(db, olddb)
            if self.device_connected:
                self.set_books_in_library(self.booklists(), reset=True)
                self.refresh_ondevice()
                self.memory_view.reset()
                self.card_a_view.reset()
                self.card_b_view.reset()
            self.set_current_library_information(current_library_name() or '', db.library_id, db.field_metadata)
            self.library_view.set_current_row(0)
        # Run a garbage collection now so that it does not freeze the
        # interface later
        gc.collect()

    def set_window_title(self) -> None:
        db = self.current_db
        restrictions = [x for x in (db.data.get_base_restriction_name(), db.data.get_search_restriction_name()) if x]
        restrictions = ' :: '.join(restrictions)
        font = QFont()
        if restrictions:
            restrictions = ' :: ' + restrictions
            font.setBold(True)
            font.setItalic(True)
        self.virtual_library.setFont(font)
        title = '{} — || {}{} ||'.format(__appname__, self.iactions['Choose Library'].library_name(), restrictions)
        self.setWindowTitle(title)

    def location_selected(self, location: str) -> None:
        """
        Called when a location icon is clicked (e.g. Library)
        """
        page = 0 if location == 'library' else 1 if location == 'main' else 2 if location == 'carda' else 3
        self.stack.setCurrentIndex(page)
        self.book_details.reset_info()
        self.layout_container.tag_browser_button.setEnabled(location == 'library')
        self.layout_container.cover_browser_button.setEnabled(location == 'library')
        self.vl_tabs.update_visibility()
        for action in self.iactions.values():
            action.location_selected(location)
        if location == 'library':
            self.virtual_library_menu.setEnabled(True)
            self.highlight_only_button.setEnabled(True)
            self.vl_tabs.setEnabled(True)
        else:
            self.virtual_library_menu.setEnabled(False)
            self.highlight_only_button.setEnabled(False)
            self.vl_tabs.setEnabled(False)
            # Reset the view in case something changed while it was invisible
            cv = self.current_view()
            assert cv is not None
            cv.reset()
        cv = self.current_view()
        assert cv is not None
        cv.refresh_book_details()
        self.set_number_of_books_shown()
        self.update_status_bar()

    def job_exception(self, job: BaseJob, dialog_title: str = _('Conversion error'), retry_func: Callable[[], object] | None = None) -> None:
        if not hasattr(self, '_modeless_dialogs'):
            self._modeless_dialogs: list[QDialog] = []
        minz = self.is_minimized_to_tray
        if self.isVisible():
            for x in list(self._modeless_dialogs):
                if not x.isVisible():
                    self._modeless_dialogs.remove(x)
        try:
            if 'calibre.ebooks.DRMError' in job.details:
                if not minz:
                    from calibre.gui2.dialogs.drm_error import DRMErrorMessage

                    d = DRMErrorMessage(self, _('Cannot convert') + ' ' + job.description.split(':')[-1].partition('(')[-1][:-1])
                    d.setModal(False)
                    d.show()
                    self._modeless_dialogs.append(d)
                return

            if 'calibre.ebooks.oeb.transforms.split.SplitError' in job.details:
                title = job.description.split(':')[-1].partition('(')[-1][:-1]
                msg = _('<p><b>Failed to convert: %s') % title
                msg += '<p>' + _('''
                Many older e-book reader devices are incapable of displaying
                EPUB files that have internal components over a certain size.
                Therefore, when converting to EPUB, calibre automatically tries
                to split up the EPUB into smaller sized pieces.  For some
                files that are large undifferentiated blocks of text, this
                splitting fails.
                <p>You can <b>work around the problem</b> by either increasing the
                maximum split size under <i>EPUB output</i> in the conversion dialog,
                or by turning on Heuristic processing, also in the conversion
                dialog. Note that if you make the maximum split size too large,
                your e-book reader may have trouble with the EPUB.
                        ''')
                if not minz:
                    d = error_dialog(self, _('Conversion failed'), msg, det_msg=job.details)
                    d.setModal(False)
                    d.show()
                    self._modeless_dialogs.append(d)
                return

            if 'calibre.ebooks.mobi.reader.mobi6.KFXError:' in job.details:
                if not minz:
                    title = job.description.split(':')[-1].partition('(')[-1][:-1]
                    msg = _('<p><b>Failed to convert: %s') % title
                    idx = job.details.index('calibre.ebooks.mobi.reader.mobi6.KFXError:')
                    msg += '<p>' + re.sub(
                        r'(https:\S+)',
                        r'<a href="\1">{}</a>'.format(_('here')),
                        job.details[idx:].partition(':')[2].strip(),
                    )
                    d = error_dialog(self, _('Conversion failed'), msg, det_msg=job.details)
                    d.setModal(False)
                    d.show()
                    self._modeless_dialogs.append(d)
                return

            if 'calibre.web.feeds.input.RecipeDisabled' in job.details:
                if not minz:
                    msg = job.details
                    msg = msg[msg.find('calibre.web.feeds.input.RecipeDisabled:') :]
                    msg = msg.partition(':')[-1]
                    d = error_dialog(self, _('Recipe Disabled'), f'<p>{msg}</p>')
                    d.setModal(False)
                    d.show()
                    self._modeless_dialogs.append(d)
                return

            if 'calibre.ebooks.conversion.ConversionUserFeedBack:' in job.details:
                if not minz:
                    import json

                    payload = job.details.rpartition('calibre.ebooks.conversion.ConversionUserFeedBack:')[-1]
                    payload = json.loads('{' + payload.partition('{')[-1])
                    d = {'info': info_dialog, 'warn': warning_dialog, 'error': error_dialog}.get(payload['level'], error_dialog)
                    d = d(self, payload['title'], '<p>{}</p>'.format(payload['msg']), det_msg=payload['det_msg'])
                    d.setModal(False)
                    d.show()
                    self._modeless_dialogs.append(d)
                return
        except Exception:
            pass
        if job.killed:
            return
        try:
            prints(job.details, file=sys.stderr)
        except Exception:
            pass
        if not minz:
            self.job_error_dialog.show_error(
                dialog_title,
                _('<b>Failed</b>') + ': ' + str(job.description),
                det_msg=job.details,
                retry_func=retry_func,
            )

    def _save_tb_state(self, gprefs: JSONConfig) -> None:
        self.tb_widget.save_state(gprefs)
        if gprefs['tag_browser_restore_tree_expansion'] and self.current_db is not None:
            tv_saved_expansions = gprefs.get('tags_view_saved_expansions', {})
            tv_saved_expansions.update({self.current_db.library_id: self.tb_widget.get_expansion_state()})
            gprefs['tags_view_saved_expansions'] = tv_saved_expansions

    def _restore_tb_expansion_state(self) -> None:
        if gprefs['tag_browser_restore_tree_expansion'] and self.current_db is not None:
            tv_saved_expansions = gprefs.get('tags_view_saved_expansions', {})
            self.tb_widget.restore_expansion_state(tv_saved_expansions.get(self.current_db.library_id))

    def read_settings(self) -> None:
        self.restore_geometry(gprefs, 'calibre_main_window_geometry', get_legacy_saved_geometry=lambda: config['main_window_geometry'])
        self.read_layout_settings()
        # The Tag browser tree is built only if its pane is visible, which is
        # known only now. It must be built before its expansion is restored.
        self.tb_widget.set_pane_is_visible(self.layout_container.tag_browser_button.isChecked())
        self._restore_tb_expansion_state()

    def write_settings(self) -> None:
        with gprefs:  # Only write to gprefs once
            self.save_geometry(gprefs, 'calibre_main_window_geometry')
            _m = self.library_view.model()
            assert _m is not None
            assert isinstance(_m, BooksModel)
            dynamic.set('sort_history', _m.sort_history)
            self.save_layout_state()
            self._save_tb_state(gprefs)

    def restart(self) -> None:
        self.quit(restart=True)

    def quit(
        self,
        checked: bool = True,
        restart: bool = False,
        debug_on_restart: bool = False,
        confirm_quit: bool = True,
        no_plugins_on_restart: bool = False,
    ) -> None:
        if self.shutting_down:
            return
        if confirm_quit and not self.confirm_quit():
            return
        self.restart_after_quit = restart
        try:
            self.shutdown()
        except Exception:
            import traceback

            traceback.print_exc()
        self.debug_on_restart = debug_on_restart
        self.no_plugins_on_restart = no_plugins_on_restart
        if self.system_tray_icon is not None and self.restart_after_quit:
            # Needed on windows to prevent multiple systray icons
            self.system_tray_icon.setVisible(False)
        qapplication_or_fail().exit()

    def _jobs_auto_close(self, nnum: int) -> None:
        if nnum == 0 and self.jobs_dialog.auto_close_calibre.isChecked():
            self.jobs_dialog.auto_close_calibre.setChecked(False)
            if self.system_tray_icon is not None and self.system_tray_icon.isVisible():
                self.show_windows()
            from calibre.gui2.dialogs.message_box import AutoCloseNotification

            app = qapplication_or_fail()
            parent = app.focusWidget() or self
            parent.raise_()
            parent.activateWindow()
            if AutoCloseNotification(parent=parent).exec() == QDialog.DialogCode.Accepted:
                self.quit(confirm_quit=False)

    def donate(self, *args: object) -> None:
        from calibre.utils.localization import localize_website_link

        open_url(QUrl(localize_website_link('https://calibre-ebook.com/donate')))

    def confirm_quit(self) -> bool:
        # Queued device jobs are included as connecting to a device runs a series
        # of short jobs and the running state of jobs is only updated periodically
        has_device_jobs = self.job_manager.has_device_jobs(queued_also=True)
        if has_device_jobs or self.job_manager.has_jobs():
            msg = _('There are active jobs. Are you sure you want to quit?')
            if has_device_jobs:
                msg = (
                    '<p>'
                    + __appname__
                    + _(''' is communicating with the device!<br>
                      Quitting may cause corruption on the device.<br>
                      Are you sure you want to quit?''')
                    + '</p>'
                )

            d = warning_dialog(self, _('Active jobs'), msg, show_copy_button=False)
            b = d.bb.addButton(_('Quit after jobs &finish'), QDialogButtonBox.ButtonRole.RejectRole)
            assert b is not None
            b.setIcon(QIcon.ic('jobs.png'))
            ok_button = d.bb.button(QDialogButtonBox.StandardButton.Ok)
            assert ok_button is not None
            ok_button.setText(_('Quit anyway'))
            d.bb.addButton(_('&Cancel'), QDialogButtonBox.ButtonRole.RejectRole)
            after_jobs_finish = False

            def jf() -> None:
                nonlocal after_jobs_finish
                after_jobs_finish = True

            b.clicked.connect(jf)
            ok_button.setAutoDefault(False)
            ok_button.setIcon(QIcon.ic('dialog_warning.png'))
            b.setDefault(True)
            if d.exec() != QDialog.DialogCode.Accepted:
                if not after_jobs_finish:
                    return False
                if self.job_manager.unfinished_jobs():
                    self.jobs_dialog.auto_close_calibre.setChecked(True)
                    return False
                # All jobs finished while the dialog was being shown

        if self.proceed_question.questions:
            msg = _('There are library updates waiting. Are you sure you want to quit?')
            if not question_dialog(self, _('Library updates waiting'), msg):
                return False

        return True

    def shutdown(self, write_settings: bool = True) -> bool:
        from time import monotonic

        from calibre.utils.mdns import stop_server_with_joinable

        wait_for_mdns_server_to_shutdown = stop_server_with_joinable()
        st = monotonic()
        timed_print('Shutdown starting...')
        self.shutting_down = True
        self.external_requests.clear()
        if (dm := self.device_manager).is_running('smartdevice'):
            dm.stop_plugin('smartdevice')
        if hasattr(self.library_view, 'connect_to_book_display_timer'):
            self.library_view.connect_to_book_display_timer.stop()
        self.shutdown_started.emit()
        self.device_manager.shutdown_event.set()
        self.show_shutdown_message()
        timed_print('Shutdown message shown...')
        self.server_change_notification_timer.stop()
        self.extra_files_watcher.clear()
        try:
            self.event_in_db.disconnect()
        except Exception:
            pass

        from calibre.customize.ui import has_library_closed_plugins

        if has_library_closed_plugins():
            self.show_shutdown_message(_('Running database shutdown plugins. This could take a few seconds...'))

        self.grid_view.shutdown()
        timed_print('Grid view shutdown')
        self.bookshelf_view.shutdown()
        timed_print('Bookshelf view shutdown')
        try:
            _shutdown_model = self.library_view.model()
            assert isinstance(_shutdown_model, BooksModel)
            db = _shutdown_model.db
            assert db is not None
            cf = db.clean
        except Exception:
            pass
        else:
            cf()
            # Save the current field_metadata for applications like calibre2opds
            # Goes here, because if cf is valid, db is valid.
            db.new_api.set_pref('field_metadata', db.field_metadata.all_metadata())
            db.commit_dirty_cache()
            db.prefs.write_serialized(prefs['library_path'])
        for action in self.iactions.values():
            action.shutting_down()
        timed_print('Actions shutdown')
        if write_settings:
            self.write_settings()
        if getattr(self, 'update_checker', None):
            self.update_checker.shutdown()
        self.listener.close()
        self.job_manager.server.close()
        self.job_manager.threaded_server.close()
        self.auto_adder.stop()
        timed_print('Various services shutdown')
        # Do not report any errors that happen after the shutdown
        # We cannot restore the original excepthook as that causes PyQt to
        # call abort() on unhandled exceptions
        import traceback

        def eh(t: type[BaseException], v: BaseException, tb: TracebackType | None) -> None:
            try:
                traceback.print_exception(t, v, tb, file=sys.stderr)
            except Exception:
                pass

        sys.excepthook = eh

        _close_model = self.library_view.model()
        assert _close_model is not None
        assert isinstance(_close_model, BooksModel)
        mb = _close_model.metadata_backup
        if mb is not None:
            mb.stop()
        timed_print('Metadata backup shutdown')

        # The device thread could be waiting for this thread to run a callback,
        # which would deadlock when joining it below. Callbacks cannot be run
        # once the database is closed, so stop it from waiting for them.
        FunctionDispatcher.release_thread(self.device_manager)
        _close_model.close()
        timed_print('Current database closed')

        try:
            if self.content_server is not None:
                # If the Content server has any sockets being closed then
                # this can take quite a long time (minutes). Tell the user that it is
                # happening.
                self.show_shutdown_message(_('Shutting down the Content server. This could take a while...'))
                s = self.content_server
                self.content_server = None
                s.exit()
                timed_print('Content server shutdown')
        except KeyboardInterrupt:
            pass
        except Exception:
            pass
        self.hide_windows()
        timed_print('Windows hidden')
        if self._spare_pool is not None:
            self._spare_pool.shutdown()
        from calibre.scraper.simple import cleanup_overseers

        wait_for_cleanup = cleanup_overseers()
        from calibre.live import async_stop_worker

        wait_for_stop = async_stop_worker()
        timed_print('Waiting for overseers, mdns, and live to shutdown')
        self.istores.join()
        wait_for_cleanup()
        wait_for_stop()
        wait_for_mdns_server_to_shutdown()
        timed_print('Waiting for device manager to shutdown')
        self.device_manager.join()
        self.shutdown_completed.emit()
        timed_print(f'Shutdown complete in {monotonic() - st:.2f}, quitting...')
        if DEBUG:
            import threading

            threads = list(threading.enumerate())
            if len(threads) > 1:
                for thread in threads:
                    if thread is not threading.main_thread():
                        timed_print('Thread still alive:', thread)
        try:
            sys.stdout.flush()  # Make sure any buffered prints are written for debug mode
        except Exception:
            pass
        return True

    def run_wizard(self, *args: object) -> None:
        if self.confirm_quit():
            self.run_wizard_b4_shutdown = True
            self.restart_after_quit = True
            try:
                self.shutdown(write_settings=False)
            except Exception:
                pass
            qapplication_or_fail().quit()

    def closeEvent(self, a0: QCloseEvent | None) -> None:
        if self.shutting_down or a0 is None:
            return
        self.write_settings()
        if self.system_tray_icon is not None and self.system_tray_icon.isVisible():
            if not dynamic['systray_msg'] and not ismacos:
                info_dialog(
                    self,
                    'calibre',
                    'calibre ' + _('will keep running in the system tray. To close it, choose <b>Quit</b> in the context menu of the system tray.'),
                    show_copy_button=False,
                ).exec()
                dynamic['systray_msg'] = True
            self.hide_windows()
            a0.ignore()
        elif self.confirm_quit():
            try:
                self.shutdown(write_settings=False)
            except Exception:
                import traceback

                traceback.print_exc()
            a0.accept()
        else:
            a0.ignore()

    # }}}


def find_tests() -> unittest.TestSuite:
    import unittest
    from threading import Event, Thread

    from calibre.gui2 import DispatchedCall

    class TestFunctionDispatcher(unittest.TestCase):
        def test_function_dispatcher_release_thread(self) -> None:
            # There is no event loop, so the calls block until released
            called: list[int] = []
            results: list[object] = []
            pending: list[DispatchedCall] = []
            waiting = Event()
            f = FunctionDispatcher(called.append)

            def on_dispatch(call: DispatchedCall, args: object, kwargs: object) -> None:
                pending.append(call)
                waiting.set()

            f.dispatch_signal.connect(on_dispatch, type=Qt.ConnectionType.DirectConnection)

            def run() -> None:
                results.append(f(1))
                results.append(f(2))

            t = Thread(target=run, daemon=True)
            t.start()
            self.assertTrue(waiting.wait(10))
            FunctionDispatcher.release_thread(t)
            t.join(10)
            self.assertFalse(t.is_alive())
            self.assertEqual(results, [None, None])
            self.assertEqual(len(pending), 1)
            f.dispatch(pending[0], (1,), {})
            self.assertFalse(called, 'abandoned call was run')
            call = DispatchedCall()
            f.dispatch(call, (3,), {})
            self.assertEqual(called, [3])
            self.assertTrue(call.finished.is_set())

    class TestRequestQueue(unittest.TestCase):
        def setUp(self) -> None:
            self.scheduled: deque[Callable[[], None]] = deque()
            self.queue = RequestQueue(self.scheduled.append)
            self.log: list[str] = []

        def process_events(self) -> None:
            while self.scheduled:
                self.scheduled.popleft()()

        def test_request_queue_nested(self) -> None:
            q, log = self.queue, self.log

            def confirm() -> None:
                log.append('ask')
                # A second click on the same link and other links arriving
                # while the dialog is being shown
                q.add(confirm, key='confirm')
                q.add(partial(log.append, 'b'), key='b')
                q.add(partial(log.append, 'b'), key='b')
                q.add(partial(log.append, 'c'), key='c')
                self.process_events()
                log.append('answered')

            q.add(confirm, key='confirm')
            self.process_events()
            self.assertEqual(log, ['ask', 'answered', 'b', 'c'])
            # The same request is allowed once the previous one is finished
            q.add(partial(log.append, 'c'), key='c')
            self.process_events()
            self.assertEqual(log[-2:], ['c', 'c'])

        def test_request_queue_continuation(self) -> None:
            q, log = self.queue, self.log
            q.add(lambda: q.continue_with(partial(log.append, 'after switch')))
            q.add(partial(log.append, 'next'))
            self.process_events()
            self.assertEqual(log, ['after switch', 'next'])

        def test_request_queue_failure_and_clear(self) -> None:
            q, log = self.queue, self.log

            def fail() -> None:
                raise ValueError('failed')

            q.add(fail)
            q.add(partial(log.append, 'next'))
            with self.assertRaises(ValueError):
                self.process_events()
            self.process_events()
            self.assertEqual(log, ['next'])
            q.add(partial(log.append, 'dropped'))
            q.clear()
            self.process_events()
            self.assertEqual(log, ['next'])

    class TestURLScheme(unittest.TestCase):
        def test_parse_calibre_url(self) -> None:
            for q, expected in (('title%3A%22%3DR%26D%22', 'title:"=R&D"'), ('title%3A%22%3DC%2B%2B%22', 'title:"=C++"'), ('a+b%20c', 'a b c')):
                self.assertEqual(parse_calibre_url(f'calibre://search/_?q={q}&vl=x%20y'), ('search', ('_',), {'q': [expected], 'vl': ['x y']}))
            self.assertEqual(parse_calibre_url('calibre://show-book/a%20b/1'), ('show-book', ('a b', '1'), {}))
            self.assertEqual(parse_calibre_url('calibre://show-note/_/tags/val_Jazz%2F'), ('show-note', ('_', 'tags', 'val_Jazz/'), {}))
            self.assertEqual(parse_calibre_url('calibre://show-note/_/tags/val_AC%2FDC/'), ('show-note', ('_', 'tags', 'val_AC/DC'), {}))
            self.assertIsNone(parse_calibre_url('file:///x'))

        def test_safe_open_url(self) -> None:
            from unittest.mock import patch

            from calibre.gui2 import safe_open_url

            with patch('calibre.gui2.open_url') as open_url, patch('calibre.gui2.prints'):
                for name in ('x.exe', 'x.hta', 'x.scr', 'x.lnk', 'x.msi', 'x.MSI', 'x.pdf.lnk', 'x.exe.', 'x.hta%20', 'x.scr%20.%20'):
                    with self.subTest(name=name):
                        safe_open_url(f'file:///folder/{name}')
                        open_url.assert_not_called()
                for url in ('file:///folder/x.pdf', 'file:///folder/lnk', 'file:///folder.msi/x.txt', 'https://example.com/x.msi'):
                    with self.subTest(url=url):
                        open_url.reset_mock()
                        safe_open_url(url)
                        open_url.assert_called_once_with(QUrl(url))

    ans = unittest.defaultTestLoader.loadTestsFromTestCase(TestURLScheme)
    ans.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestFunctionDispatcher))
    ans.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestRequestQueue))
    return ans
