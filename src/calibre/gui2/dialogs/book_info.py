#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

import textwrap
from contextlib import suppress
from enum import IntEnum
from typing import TYPE_CHECKING, cast

from qt.core import (
    QAction,
    QBrush,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QIcon,
    QKeySequence,
    QLabel,
    QListView,
    QModelIndex,
    QObject,
    QPalette,
    QPixmap,
    QPushButton,
    QShortcut,
    QSize,
    QSplitter,
    Qt,
    QTimer,
    QToolButton,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

from calibre import fit_image
from calibre.db.constants import RESOURCE_URL_SCHEME
from calibre.db.listeners import EventType
from calibre.gui2 import BOOK_DETAILS_DISPLAY_DEBOUNCE_DELAY, NO_URL_FORMATTING, error_dialog, gprefs, qapplication_or_fail
from calibre.gui2.book_details import DropMixin, create_open_cover_with_menu, details_context_menu_event, render_html, resolved_css, set_html
from calibre.gui2.text_find_bar import TextFindBar
from calibre.gui2.ui import get_gui
from calibre.gui2.widgets import CoverView
from calibre.gui2.widgets2 import Dialog, HTMLDisplay
from calibre.startup import connect_lambda
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Callable

    from qt.core import QContextMenuEvent, QDropEvent, QImage, QMenu, QMouseEvent, QResizeEvent, QUrl

    from calibre.db.legacy import LibraryDatabase
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.gui2.book_details import BookInfo as BookDetailsBrowser
    from calibre.gui2.library.views import BooksView
    from calibre.gui2.open_with import Entry
    from calibre.gui2.ui import Main


class Cover(CoverView):
    open_with_requested = pyqtSignal(object)
    choose_open_with_requested = pyqtSignal()
    copy_to_clipboard_requested = pyqtSignal()
    download_cover = pyqtSignal()
    resize_requested = pyqtSignal(object)
    size_hint_callback: Callable[[QSize], QSize] = lambda x: x

    def __init__(self, parent: QWidget | None, show_size: bool = False, read_only: bool = False) -> None:
        CoverView.__init__(self, parent, show_size=show_size)
        self.read_only = read_only
        if read_only:
            self.setAcceptDrops(False)

    def resizeEvent(self, event: QResizeEvent | None) -> None:
        super().resizeEvent(event)
        self.resize_requested.emit(event)

    def sizeHint(self) -> QSize:
        return self.size_hint_callback(super().sizeHint())

    def copy_to_clipboard(self) -> None:
        self.copy_to_clipboard_requested.emit()

    def build_context_menu(self) -> QMenu:
        ans = CoverView.build_context_menu(self)
        if self.read_only:
            # Only copying the cover is possible
            for action in ans.actions():
                if action.text() != _('Copy cover'):
                    ans.removeAction(action)
            return ans
        create_open_cover_with_menu(self, ans)
        download = ans.addAction(QIcon.ic('download-metadata.png'), _('Download cover from internet'))
        assert download is not None
        download.triggered.connect(self.download_cover)
        return ans

    def open_with(self, entry: Entry | None) -> None:
        self.open_with_requested.emit(entry)

    def choose_open_with(self) -> None:
        self.choose_open_with_requested.emit()

    def mouseDoubleClickEvent(self, event: QMouseEvent | None) -> None:
        assert event is not None
        event.accept()
        self.open_with_requested.emit(None)

    def set_marked(self, marked: object) -> None:
        if marked:
            marked_brush = QBrush(Qt.GlobalColor.darkGray if qapplication_or_fail().is_dark_theme else Qt.GlobalColor.lightGray)
            self.set_background(marked_brush)
        else:
            self.set_background()


class Configure(Dialog):
    def __init__(self, db: LibraryDatabase, parent: QWidget | None = None) -> None:
        self.db = db
        Dialog.__init__(self, _('Configure the Book details window'), 'book-details-popup-conf', parent)

    def setup_ui(self) -> None:
        from calibre.gui2.preferences.look_feel_tabs import DisplayedFields, move_field_down, move_field_up

        self.l = QVBoxLayout(self)
        self.field_display_order = fdo = QListView(self)
        self.model = DisplayedFields(self.db, fdo, pref_name='popup_book_display_fields')
        self.model.initialize()
        fdo.setModel(self.model)
        fdo.setAlternatingRowColors(True)
        del self.db
        self.l.addWidget(QLabel(_('Select displayed metadata')))
        h = QHBoxLayout()
        h.addWidget(fdo)
        v = QVBoxLayout()
        self.mub = b = QToolButton(self)
        self.ds = s = QShortcut(QKeySequence('Ctrl+Up'), self)
        s.activated.connect(b.click)
        connect_lambda(b.clicked, self, lambda self: move_field_up(fdo, self.model))
        b.setIcon(QIcon.ic('arrow-up.png'))
        b.setToolTip(_('Move the selected field up [{}]').format(str(s.key().toString(QKeySequence.SequenceFormat.NativeText))))
        v.addWidget(b), v.addStretch(10)

        self.mud = b = QToolButton(self)
        self.ds = s = QShortcut(QKeySequence('Ctrl+Down'), self)
        s.activated.connect(b.click)
        b.setIcon(QIcon.ic('arrow-down.png'))
        b.setToolTip(_('Move the selected field down [{}]').format(str(s.key().toString(QKeySequence.SequenceFormat.NativeText))))
        connect_lambda(b.clicked, self, lambda self: move_field_down(fdo, self.model))
        v.addWidget(b)
        h.addLayout(v)

        self.l.addLayout(h)
        txt = QLabel(
            '<p>'
            + _('Note: <b>comments</b>-like columns will always be displayed at the end unless their "Heading position" is "Show heading to the side"')
            + '</p>'
        )
        txt.setWordWrap(True)
        self.l.addWidget(txt)

        b = self.bb.addButton(_('Restore &defaults'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.clicked.connect(self.restore_defaults)
        b = self.bb.addButton(_('Select &all'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.clicked.connect(self.select_all)
        b = self.bb.addButton(_('Select &none'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.clicked.connect(self.select_none)
        self.l.addWidget(self.bb)
        self.setMinimumHeight(500)

    def select_all(self) -> None:
        self.model.toggle_all(True)

    def select_none(self) -> None:
        self.model.toggle_all(False)

    def restore_defaults(self) -> None:
        self.model.initialize(use_defaults=True)

    def accept(self) -> None:
        self.model.commit()
        return Dialog.accept(self)


class Details(HTMLDisplay):
    notes_resource_scheme = RESOURCE_URL_SCHEME

    def __init__(self, book_info: BookDetailsBrowser, parent: QWidget | None = None, allow_context_menu: bool = True, is_locked: bool = False) -> None:
        HTMLDisplay.__init__(self, parent)
        self.book_info = book_info
        self.edit_metadata = getattr(parent, 'edit_metadata', None)
        self.setDefaultStyleSheet(resolved_css())
        self.allow_context_menu = allow_context_menu
        self.is_locked = is_locked

    def get_base_qurl(self) -> QUrl | None:
        return getattr(self.book_info, 'base_url_for_current_book', None)

    def sizeHint(self) -> QSize:
        return QSize(350, 350)

    def contextMenuEvent(self, e: QContextMenuEvent | None) -> None:
        assert e is not None
        if self.allow_context_menu:
            details_context_menu_event(self, e, self.book_info, edit_metadata=None if self.is_locked else self.edit_metadata)


class DialogNumbers(IntEnum):
    Slaved = 0
    Locked = 1
    DetailsLink = 2


class ListenerSignal(QObject):
    # We need to create a long-lived object to contain a metadata changed
    # signal. Creating the listener in BookInfo doesn't work because the
    # weakref dies for some reason. Instead the BookInfo object connects to
    # this signal.
    metadata_changed = pyqtSignal()


listener_object = ListenerSignal()


def book_metatada_changed(event_type: EventType, library_id: str, event_data: object) -> None:
    if event_type not in (
        EventType.book_created,
        EventType.books_removed,
        EventType.book_edited,
        EventType.indexing_progress_changed,
    ):
        listener_object.metadata_changed.emit()


class BookInfo(QDialog, DropMixin):
    closed = pyqtSignal(object)
    open_cover_with = pyqtSignal(object, object)

    def __init__(
        self,
        parent: Main,
        view: BooksView,
        row: int | QModelIndex,
        link_delegate: Callable[[str, QWidget | None], object] | None,
        dialog_number: DialogNumbers | None = None,
        library_id: str | None = None,
        library_path: str | None = None,
        book_id: int | None = None,
    ) -> None:
        QDialog.__init__(self, parent)
        DropMixin.__init__(self)
        self.files_dropped.connect(self.on_files_dropped)
        self.remote_file_dropped.connect(self.on_remote_file_dropped)
        self.dialog_number = dialog_number
        self.library_id = library_id
        self.marked = None
        self.gui = parent
        self.splitter = QSplitter(self)
        self._l = l = QVBoxLayout(self)
        self.setLayout(l)
        l.addWidget(self.splitter)
        # Dropped files are added to the current library
        self.setAcceptDrops(library_path is None)

        # A book from another library cannot be changed
        self.cover = Cover(self, show_size=gprefs['bd_overlay_cover_size'], read_only=library_path is not None)
        self.cover.copy_to_clipboard_requested.connect(self.copy_cover_to_clipboard)
        self.cover.resize_requested.connect(self.cover_view_resized)
        if library_path is None:
            self.cover.download_cover.connect(self.download_cover)
            self.cover.cover_changed.connect(self.cover_changed)
            self.cover.open_with_requested.connect(self.open_with)
            self.cover.choose_open_with_requested.connect(self.choose_open_with)
        self.cover_pixmap = None
        self.cover.size_hint_callback = self.details_size_hint
        self.splitter.addWidget(self.cover)

        self.details = Details(
            parent.book_details.book_info,
            self,
            allow_context_menu=library_path is None,
            is_locked=dialog_number == DialogNumbers.Locked,
        )
        self.details.anchor_clicked.connect(self.on_link_clicked)
        self.link_delegate = link_delegate
        self.details.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        palette = self.details.palette()
        self.details.setAcceptDrops(False)
        palette.setBrush(QPalette.ColorRole.Base, Qt.GlobalColor.transparent)
        self.details.setPalette(palette)

        self.c = QWidget(self)
        l2 = QGridLayout(self.c)
        l2.setContentsMargins(0, 0, 0, 0)
        self.c.setLayout(l2)
        l2.addWidget(self.details, 0, 0, 1, -1)
        self.find_bar = TextFindBar(self.details, self.c)
        self.find_bar.install_shortcuts(self, Qt.ShortcutContext.WindowShortcut)
        l2.addWidget(self.find_bar, 1, 0, 1, -1)
        self.splitter.addWidget(self.c)

        self.fit_cover = QCheckBox(_('Fit &cover within view'), self)
        self.fit_cover.setChecked(gprefs.get('book_info_dialog_fit_cover', True))
        self.hl = hl = QHBoxLayout()
        hl.setContentsMargins(0, 0, 0, 0)
        l2.addLayout(hl, l2.rowCount(), 0, 1, -1)
        hl.addWidget(self.fit_cover), hl.addStretch()
        if self.dialog_number == DialogNumbers.Slaved:
            self.previous_button = QPushButton(QIcon.ic('previous.png'), _('&Previous'), self)
            self.previous_button.clicked.connect(self.previous)
            l2.addWidget(self.previous_button, l2.rowCount(), 0)
            self.next_button = QPushButton(QIcon.ic('next.png'), _('&Next'), self)
            self.next_button.clicked.connect(self.next)
            l2.addWidget(self.next_button, l2.rowCount() - 1, 1)
            self.ns = QShortcut(QKeySequence('Alt+Right'), self)
            self.ns.activated.connect(self.next)
            self.ps = QShortcut(QKeySequence('Alt+Left'), self)
            self.ps.activated.connect(self.previous)
            self.next_button.setToolTip(_('Next [%s]') % str(self.ns.key().toString(QKeySequence.SequenceFormat.NativeText)))
            self.previous_button.setToolTip(_('Previous [%s]') % str(self.ps.key().toString(QKeySequence.SequenceFormat.NativeText)))

        self.path_to_book = None
        self.current_row = None
        self.book_id: int | None = None
        self.slave_connected = False
        self.slave_debounce_timer = t = QTimer(self)
        t.setInterval(BOOK_DETAILS_DISPLAY_DEBOUNCE_DELAY)
        t.setSingleShot(True)
        t.timeout.connect(self._debounce_refresh)
        self.update_debounce_timer = t = QTimer(self)
        t.setInterval(BOOK_DETAILS_DISPLAY_DEBOUNCE_DELAY)
        t.setSingleShot(True)
        t.timeout.connect(self.do_update_book_details)
        if library_path is not None:
            self.view = None
            db = get_gui(fail_if_absent=True).library_broker.get_library(library_path)
            dbn = db.new_api
            if book_id is None or not dbn.has_id(book_id):
                raise ValueError(_("Book {} doesn't exist").format(book_id))
            mi = dbn.get_metadata(book_id, get_cover=False)
            mi.set('cover_data', [None, dbn.cover(book_id, as_image=True)])  # a QImage for display
            mi.path = None
            mi.format_files = {}
            mi.formats = []
            mi.marked = ''
            mi.field_metadata = db.field_metadata
            mi.external_library_path = library_path
            self.refresh(row, mi)
        else:
            self.view = view
            if dialog_number == DialogNumbers.Slaved:
                self.slave_connected = True
                self.view.model().new_bookdisplay_data.connect(self.slave)
            if book_id:
                self.refresh(row, self.metadata_for_book(book_id))
            else:
                self.refresh(row)

            ema = get_gui(fail_if_absent=True).iactions['Edit Metadata'].menuless_qaction
            a = self.ema = QAction('edit metadata', self)
            a.setShortcut(ema.shortcut())
            self.addAction(a)
            a.triggered.connect(self.edit_metadata)
            vb = get_gui(fail_if_absent=True).iactions['View'].menuless_qaction
            a = self.vba = QAction('view book', self)
            a.setShortcut(vb.shortcut())
            a.triggered.connect(self.view_book)
            self.addAction(a)
            self.clabel = QLabel(
                '<div style="text-align: right"><a href="calibre:conf" title="{}" style="text-decoration: none">{}</a>'.format(
                    _('Configure this view'), _('Configure')
                )
            )
            self.clabel.linkActivated.connect(self.configure)
            hl.addWidget(self.clabel)
        self.fit_cover.stateChanged.connect(self.toggle_cover_fit)
        if dialog_number == DialogNumbers.Locked:
            get_gui(fail_if_absent=True).current_db.new_api.add_listener(book_metatada_changed, check_already_added=True)
            listener_object.metadata_changed.connect(self.do_update_book_details_debounce, type=Qt.ConnectionType.QueuedConnection)
        self.restore_geometry(gprefs, self.geometry_string('book_info_dialog_geometry'))
        try:
            self.splitter.restoreState(gprefs.get(self.geometry_string('book_info_dialog_splitter_state')))
        except Exception:
            pass

    def do_update_book_details_debounce(self) -> None:
        self.update_debounce_timer.start()

    def metadata_for_book(self, book_id: int) -> Metadata:
        db = get_gui(fail_if_absent=True).current_db
        dbn = db.new_api
        mi = dbn.get_metadata(book_id, get_cover=False)
        mi.set('cover_data', [None, dbn.cover(book_id, as_image=True)])  # a QImage for display
        mi.path = dbn.get_book_path(book_id, sep='/')
        mi.format_files = dbn.format_files(book_id)
        mi.marked = db.data.get_marked(book_id)
        mi.field_metadata = db.field_metadata
        return mi

    def shown_book_id(self) -> int | None:
        # Row numbers change when the book list is sorted or searched, so
        # always identify the book by its id
        if self.view is None or self.book_id is None:
            return None
        db = get_gui(fail_if_absent=True).current_db
        return self.book_id if db.new_api.has_id(self.book_id) else None

    def do_update_book_details(self) -> None:
        book_id = self.shown_book_id()
        if book_id is None:
            return
        view = self.view
        assert view is not None
        row = get_gui(fail_if_absent=True).current_db.data.safe_id_to_index(book_id)
        if row < 0:
            # Not in the book list, because of a search, for example
            assert self.current_row is not None
            self.refresh(self.current_row, self.metadata_for_book(book_id))
        else:
            self.refresh(row, view.model().get_book_display_info(row))

    def on_files_dropped(self, event: QDropEvent | None, paths: list[str]) -> None:
        if self.book_id is not None:
            gui = get_gui(fail_if_absent=True)
            gui.iactions['Add Books'].files_dropped_on_book(event, paths, cid=self.book_id)

    def on_remote_file_dropped(self, url: str, fname: str) -> None:
        if self.book_id is not None:
            gui = get_gui(fail_if_absent=True)
            gui.iactions['Add Books'].remote_file_dropped_on_book(url, fname, cid=self.book_id)

    def geometry_string(self, txt: str) -> str:
        if self.dialog_number is None or self.dialog_number == DialogNumbers.Slaved:
            return txt
        return txt + '_' + str(int(self.dialog_number))

    def sizeHint(self) -> QSize:
        try:
            screen = self.screen()
            assert screen is not None
            geom = screen.availableSize()
            screen_height = geom.height() - 100
            screen_width = geom.width() - 100
            return QSize(max(int(screen_width / 2), 700), screen_height)
        except Exception:
            return QSize(800, 600)

    def view_book(self) -> None:
        book_id = self.shown_book_id()
        if book_id is not None:
            get_gui(fail_if_absent=True).iactions['View']._view_calibre_books((book_id,))

    def edit_metadata(self) -> None:
        book_id = self.shown_book_id()
        if book_id is None:
            return
        gui = get_gui(fail_if_absent=True)
        row = gui.current_db.data.safe_id_to_index(book_id)
        if row < 0:
            error_dialog(self, _('Cannot edit metadata'), _('This book is not in the book list currently. Clear any searches and try again.'), show=True)
            return
        em = gui.iactions['Edit Metadata']
        with em.different_parent(self):
            em.edit_metadata_for([row], [book_id], bulk=False)

    def configure(self) -> None:
        d = Configure(get_gui(fail_if_absent=True).current_db, self)
        if d.exec() == QDialog.DialogCode.Accepted:
            self.do_update_book_details()

    def on_link_clicked(self, qurl: QUrl) -> None:
        link = str(qurl.toString(NO_URL_FORMATTING))
        if self.link_delegate is not None:
            self.link_delegate(link, self)

    def done(self, a0: int) -> None:
        self.save_geometry(gprefs, self.geometry_string('book_info_dialog_geometry'))
        gprefs[self.geometry_string('book_info_dialog_splitter_state')] = bytearray(self.splitter.saveState())
        ret = QDialog.done(self, a0)
        if self.slave_connected:
            view = self.view
            assert view is not None
            view.model().new_bookdisplay_data.disconnect(self.slave)
        self.slave_debounce_timer.stop()  # OK if it isn't running
        self.update_debounce_timer.stop()
        self.view = self.link_delegate = self.gui = None
        self.closed.emit(self)
        with suppress(Exception):
            listener_object.metadata_changed.disconnect(self.do_update_book_details_debounce)
        return ret

    def cover_changed(self, data: bytes | QPixmap) -> None:
        view = self.view
        assert view is not None
        book_id = self.shown_book_id()
        if book_id is not None:
            db = view.model().db
            assert db is not None
            db.set_cover(book_id, data)
        gui = self.gui
        assert gui is not None
        gui.refresh_cover_browser()
        ci = view.currentIndex()
        if ci.isValid():
            view.model().current_changed(ci, ci)

    def details_size_hint(self, sz: QSize = QSize()) -> QSize:
        return QSize(350, 550)

    def toggle_cover_fit(self, state: int) -> None:
        gprefs.set('book_info_dialog_fit_cover', self.fit_cover.isChecked())
        self.resize_cover()

    def cover_view_resized(self, event: QResizeEvent | None) -> None:
        QTimer.singleShot(1, self.resize_cover)

    def slave(self, mi: Metadata) -> None:
        self._mi_for_debounce = mi
        self.slave_debounce_timer.start()  # start() will automatically reset the timer if it was already running

    def library_about_to_change(self) -> None:
        self.slave_debounce_timer.stop()
        self.book_id = None

    def _debounce_refresh(self) -> None:
        mi, self._mi_for_debounce = self._mi_for_debounce, None
        assert mi is not None
        self.refresh(mi.row_number, mi)

    def move_by(self, a0: int = 1) -> None:
        view = self.view
        assert view is not None
        idx = view.currentIndex()
        if idx.isValid():
            m = view.model()
            ni = m.index(idx.row() + a0, idx.column())
            if ni.isValid():
                if view.isVisible():
                    view.scrollTo(ni)
                view.setCurrentIndex(ni)

    def next(self) -> None:
        self.move_by()

    def previous(self) -> None:
        self.move_by(-1)

    def resize_cover(self) -> None:
        if self.cover_pixmap is None:
            self.cover.set_marked(self.marked)
            return
        pixmap = self.cover_pixmap
        if self.fit_cover.isChecked() and not pixmap.isNull():
            scaled, new_width, new_height = fit_image(pixmap.width(), pixmap.height(), self.cover.size().width() - 10, self.cover.size().height() - 10)
            if scaled:
                try:
                    dpr = self.devicePixelRatioF()
                except AttributeError:
                    dpr = self.devicePixelRatio()
                pixmap = pixmap.scaled(
                    int(dpr * new_width),
                    int(dpr * new_height),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                pixmap.setDevicePixelRatio(dpr)
        self.cover.set_pixmap(pixmap)
        self.cover.set_marked(self.marked)
        self.update_cover_tooltip()

    def copy_cover_to_clipboard(self) -> None:
        if self.cover_pixmap is not None:
            clipboard = qapplication_or_fail().clipboard()
            assert clipboard is not None
            clipboard.setPixmap(self.cover_pixmap)

    def download_cover(self) -> None:
        from calibre.gui2.book_details import download_cover

        book_id = self.shown_book_id()
        if book_id is not None:
            if pmap := download_cover(self, book_id, self.cover_pixmap):
                self.cover_changed(pmap)

    def update_cover_tooltip(self) -> None:
        tt = ''
        if self.marked:
            tt += _('This book is marked') if self.marked in {True, 'true'} else _('This book is marked as: %s') % self.marked
            tt += '\n\n'

        if self.path_to_book is not None:
            tt += textwrap.fill(_('Path: {}').format(self.path_to_book))
            tt += '\n\n'

        if self.cover_pixmap is not None:
            sz = self.cover_pixmap.size()
            tt += _('Cover size: %(width)d x %(height)d pixels') % dict(width=sz.width(), height=sz.height())
        self.cover.setToolTip(tt)
        self.cover.pixmap_size = sz.width(), sz.height()

    def refresh(self, row: int | QModelIndex, mi: Metadata | None = None) -> None:
        if isinstance(row, QModelIndex):
            row = row.row()
        if row == self.current_row and mi is None:
            return
        if mi is None:
            view = self.view
            assert view is not None
            mi = view.model().get_book_display_info(row)
        if mi is None:
            # Indicates books was deleted from library, or row numbers have
            # changed
            return
        if self.dialog_number == DialogNumbers.Slaved:
            view = self.view
            assert view is not None
            self.previous_button.setEnabled(row != 0)
            self.next_button.setEnabled(row != view.model().rowCount(QModelIndex()) - 1)
            self.setWindowTitle(mi.title + ' ' + _('(the current book)'))
        elif self.library_id is not None:
            self.setWindowTitle(mi.title + ' ' + _('(from {})').format(self.library_id))
        else:
            self.setWindowTitle(mi.title + ' ' + _('(will not change)'))
        self.current_row = row
        self.book_id = mi.id
        self.cover_pixmap = QPixmap.fromImage(cast('QImage', mi.cover_data[1]))
        self.path_to_book = getattr(mi, 'path', None)
        try:
            dpr = self.devicePixelRatioF()
        except AttributeError:
            dpr = self.devicePixelRatio()
        self.cover_pixmap.setDevicePixelRatio(dpr)
        self.marked = mi.marked
        self.resize_cover()
        html = render_html(mi, True, self, pref_name='popup_book_display_fields')[0]
        set_html(mi, html, self.details)
        self.update_cover_tooltip()

    def open_with(self, entry: Entry) -> None:
        book_id = self.shown_book_id()
        if book_id is not None:
            self.open_cover_with.emit(book_id, entry)

    def choose_open_with(self) -> None:
        from calibre.gui2.open_with import choose_program

        entry = choose_program('cover_image', self)
        if entry is not None:
            self.open_with(entry)


if __name__ == '__main__':
    from calibre.gui2 import Application
    from calibre.library import db

    app = Application([])
    dbx = db()
    setattr(app, 'current_db', dbx)
    setattr(get_gui, 'ans', app)
    d = Configure(dbx)
    d.exec()
    del d
    del app
