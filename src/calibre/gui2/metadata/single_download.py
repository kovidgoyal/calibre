#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

from calibre.utils.localization import _, ngettext

DEBUG_DIALOG = False

# Imports {{{
import os
import time
from io import BytesIO
from operator import attrgetter
from queue import Empty, Queue
from threading import Event, Thread
from typing import TYPE_CHECKING

from qt.core import (
    QAbstractItemView,
    QAbstractListModel,
    QAbstractTableModel,
    QApplication,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QIcon,
    QItemSelectionModel,
    QLabel,
    QListView,
    QMenu,
    QMessageBox,
    QModelIndex,
    QObject,
    QPalette,
    QPixmap,
    QPushButton,
    QRect,
    QRectF,
    QSize,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStringListModel,
    QStyle,
    QStyledItemDelegate,
    Qt,
    QTableView,
    QTextBrowser,
    QTextDocument,
    QTimer,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

from calibre import force_unicode, prepare_string_for_xml
from calibre.customize.ui import disable_plugin, metadata_plugins
from calibre.db.constants import COVER_FILE_NAME, DATA_DIR_NAME
from calibre.ebooks.metadata import authors_to_string, rating_to_stars
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.opf2 import OPF
from calibre.ebooks.metadata.sources.identify import urls_from_identifiers
from calibre.gui2 import choose_save_file, error_dialog, gprefs, qapplication_or_fail, rating_font
from calibre.gui2.progress_indicator import SpinAnimator
from calibre.gui2.widgets2 import HTMLDisplay
from calibre.library.comments import comments_to_html
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.date import UNDEFINED_DATE, as_utc, format_date, fromordinal, utcnow
from calibre.utils.img import image_to_data, save_image
from calibre.utils.ipc.simple_worker import WorkerError, fork_job
from calibre.utils.logging import GUILog as Log
from calibre.utils.resources import get_image_path as I

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from datetime import datetime
    from types import EllipsisType

    from _typeshed import SupportsRichComparison
    from qt.core import QColor, QKeyEvent, QPainter, QPoint, QResizeEvent, QStyleOptionViewItem, QUrl

    from calibre.ebooks.metadata.sources.base import Source

    type CoverItem = tuple[str, QPixmap, QPixmap | None, bool]
    type CoverResult = tuple[str, int, int, str, bytes]


class BrowserFailureNotifier(QObject):
    """Tells the user, once per session, when the browser used by some
    metadata sources cannot be used, for example because installing it failed.
    The sources manage without it, so this is not worth interrupting the user
    over, the details are in the logs of the downloads."""

    failed = pyqtSignal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.reported = False
        self.failed.connect(self.report, type=Qt.ConnectionType.QueuedConnection)

    def report(self, message: str) -> None:
        from calibre.gui2.ui import get_gui

        if self.reported or (gui := get_gui()) is None:
            return
        self.reported = True
        # The first paragraph is the explanation, the rest is the traceback
        summary = message.strip().partition('\n\n')[0]
        gui.status_bar.show_message(_('Some metadata sources cannot be used. {}').format(summary), 30_000)


browser_failure_notifier: BrowserFailureNotifier | None = None


def watch_for_browser_failures() -> None:
    """Have failures to launch the browser used by metadata sources reported to
    the user. Must be called in the GUI thread, before metadata_job_env()."""
    global browser_failure_notifier
    if browser_failure_notifier is None:
        browser_failure_notifier = BrowserFailureNotifier(qapplication_or_fail())


def metadata_job_env() -> dict[str, str]:
    from calibre.web.automate.metadata import env_for_metadata_jobs, session_worker

    if (notifier := browser_failure_notifier) is not None:
        session_worker.on_launch_failure = notifier.failed.emit
    return env_for_metadata_jobs()


# Set once the user agrees to camoufox being downloaded, so that they are not
# asked again while the download, which takes a while, is still in progress
camoufox_download_approved = False


def camoufox_download_needed() -> bool:
    from calibre.web.automate import download_deps
    from calibre.web.automate.metadata import deps

    # Live versions of download_deps older than this calibre lack the function
    check: Callable[[], bool] = getattr(deps(), 'camoufox_download_needed', download_deps.camoufox_download_needed)
    return check()


def confirm_camoufox_download(parent: QWidget | None, capabilities: Iterable[str]) -> bool:
    """Ask the user for permission to download the Camoufox browser, if any of
    the enabled metadata sources with the specified capabilities need it and it
    is not already installed. The user can instead choose to disable those
    sources. Returns False if the user cancelled, in which case no metadata
    should be downloaded. Must be called in the GUI thread."""
    global camoufox_download_approved
    if camoufox_download_approved:
        return True
    sources = [p for p in metadata_plugins(capabilities) if p.uses_camoufox_worker and p.is_configured()]
    if not sources or not camoufox_download_needed():
        return True
    names = ', '.join(sorted(p.name for p in sources))
    d = QMessageBox(parent)
    d.setIcon(QMessageBox.Icon.Question)
    d.setWindowTitle(_('Download the Camoufox browser?'))
    d.setText(
        '<p>'
        + ngettext(
            'The metadata source <b>{0}</b> needs the Camoufox web browser, as the website it downloads from blocks other automated access.',
            'The metadata sources <b>{0}</b> need the Camoufox web browser, as the websites they download from block other automated access.',
            len(sources),
        ).format(prepare_string_for_xml(names))
    )
    d.setInformativeText(
        '<p>'
        + _(
            'Camoufox is a modified version of the Firefox browser that calibre runs invisibly in the background.'
            ' It is not installed yet, so calibre must download it. The download is over a gigabyte in size'
            ' and is installed separately from any other browsers you have. The sources that need it are not used until the download completes.'
        )
        + '<p>'
        + ngettext(
            'Do you want to download Camoufox? You can, instead, disable the source that needs it.',
            'Do you want to download Camoufox? You can, instead, disable the sources that need it.',
            len(sources),
        )
    )
    d.setTextFormat(Qt.TextFormat.RichText)
    download_button = d.addButton(_('&Download Camoufox'), QMessageBox.ButtonRole.AcceptRole)
    disable_button = d.addButton(ngettext('D&isable the source', 'D&isable the sources', len(sources)), QMessageBox.ButtonRole.DestructiveRole)
    cancel_button = d.addButton(QMessageBox.StandardButton.Cancel)
    d.setDefaultButton(download_button)
    d.setEscapeButton(cancel_button)
    d.exec()
    clicked = d.clickedButton()
    if clicked is download_button:
        camoufox_download_approved = True
        return True
    if clicked is disable_button:
        for p in sources:
            disable_plugin(p)
        return True
    return False


# }}}


class RichTextDelegate(QStyledItemDelegate):  # {{{
    def __init__(self, parent: QObject | None = None, max_width: int = 160) -> None:
        QStyledItemDelegate.__init__(self, parent)
        self.max_width = max_width
        self.dummy_model = QStringListModel([' '], self)
        self.dummy_index = self.dummy_model.index(0)

    def to_doc(self, index: QModelIndex, option: QStyleOptionViewItem | None = None) -> QTextDocument:
        doc = QTextDocument()
        if option is not None and option.state & QStyle.StateFlag.State_Selected:
            p = option.palette
            group = QPalette.ColorGroup.Active if option.state & QStyle.StateFlag.State_Active else QPalette.ColorGroup.Inactive
            c = p.color(group, QPalette.ColorRole.HighlightedText)
            c = 'rgb({}, {}, {})'.format(*c.getRgb()[:3])
            doc.setDefaultStyleSheet(f' * {{ color: {c} }}')
        doc.setHtml(index.data() or '')
        return doc

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        doc = self.to_doc(index, option=option)
        ans = doc.size().toSize()
        if ans.width() > self.max_width - 10:
            ans.setWidth(self.max_width)
        ans.setHeight(ans.height() + 10)
        return ans

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        QStyledItemDelegate.paint(self, painter, option, self.dummy_index)
        assert painter is not None
        painter.save()
        painter.setClipRect(QRectF(option.rect))
        painter.translate(option.rect.topLeft())
        self.to_doc(index, option).drawContents(painter)
        painter.restore()


# }}}


class CoverDelegate(QStyledItemDelegate):  # {{{
    ICON_SIZE = 150, 200

    needs_redraw = pyqtSignal()

    def __init__(self, parent: QWidget) -> None:
        QStyledItemDelegate.__init__(self, parent)
        self.animator = SpinAnimator(self)
        self.animator.updated.connect(self.needs_redraw)
        self.color = parent.palette().color(QPalette.ColorRole.WindowText)
        self.spinner_width = 64

    def start_animation(self) -> None:
        self.animator.start()

    def stop_animation(self) -> None:
        self.animator.stop()

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        QStyledItemDelegate.paint(self, painter, option, index)
        style = QApplication.style()
        assert style is not None
        waiting = self.animator.is_running() and bool(index.data(Qt.ItemDataRole.UserRole))
        if waiting:
            assert painter is not None
            rect = QRect(0, 0, self.spinner_width, self.spinner_width)
            rect.moveCenter(option.rect.center())
            self.animator.draw(painter, rect, self.color)
        else:
            # Ensure the cover is rendered over any selection rect
            style.drawItemPixmap(
                painter,
                option.rect,
                Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter,
                QPixmap(index.data(Qt.ItemDataRole.DecorationRole)),
            )


# }}}


class ResultsModel(QAbstractTableModel):  # {{{
    COLUMNS = ('#', _('Title'), _('Published'), _('Has cover'), _('Has summary'))
    HTML_COLS = (1, 2)
    ICON_COLS = (3, 4)

    def __init__(self, results: list[Metadata], parent: QObject | None = None) -> None:
        QAbstractTableModel.__init__(self, parent)
        self.results = results
        self.yes_icon = QIcon.ic('ok.png')

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return len(self.results)

    def columnCount(self, parent: QModelIndex | None = None) -> int:
        return len(self.COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int | EllipsisType = ...) -> str | None:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            try:
                return self.COLUMNS[section]
            except Exception:
                return None
        return None

    def data_as_text(self, book: Metadata, col: int) -> str | None:
        if col == 0:
            return str(book.gui_rank + 1)
        if col == 1:
            t = book.title or _('Unknown')
            a = authors_to_string(book.authors) if book.authors else ''
            return f'<b>{t}</b><br><i>{a}</i>'
        if col == 2:
            d = format_date(book.pubdate, 'yyyy') if book.pubdate else _('Unknown')
            p = book.publisher or ''
            return f'<b>{d}</b><br><i>{p}</i>'

    def data(self, index: QModelIndex, role: int | EllipsisType = ...) -> object:
        row, col = index.row(), index.column()
        try:
            book = self.results[row]
        except Exception:
            return None
        if role == Qt.ItemDataRole.DisplayRole and col not in self.ICON_COLS:
            res = self.data_as_text(book, col)
            if res:
                return res
            return None
        elif role == Qt.ItemDataRole.DecorationRole and col in self.ICON_COLS:
            if col == 3 and getattr(book, 'has_cached_cover_url', False):
                return self.yes_icon
            if col == 4 and book.comments:
                return self.yes_icon
        elif role == Qt.ItemDataRole.UserRole:
            return book
        elif role == Qt.ItemDataRole.ToolTipRole and col == 3:
            return _(
                'The "has cover" indication is not fully\n'
                'reliable. Sometimes results marked as not\n'
                'having a cover will find a cover in the download\n'
                'cover stage, and vice versa.'
            )

        return None

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
        key: Callable[[Metadata], SupportsRichComparison]
        if column == 0:
            key = attrgetter('gui_rank')
        elif column == 1:
            key = attrgetter('title')
        elif column == 2:

            def dategetter(x: Metadata) -> datetime:
                pd = getattr(x, 'pubdate', None)
                if pd is None:
                    pd = UNDEFINED_DATE
                return as_utc(pd)

            key = dategetter
        elif column == 3:
            key = attrgetter('has_cached_cover_url')
        elif column == 4:

            def key(x: Metadata) -> bool:
                return bool(x.comments)

        else:

            def key(x: Metadata) -> SupportsRichComparison:
                return x  # ty: ignore[invalid-explicit-return] never used as there are only five columns

        self.beginResetModel()
        self.results.sort(key=key, reverse=order == Qt.SortOrder.AscendingOrder)
        self.endResetModel()


# }}}


class ResultsView(QTableView):  # {{{
    show_details_signal = pyqtSignal(object)
    book_selected = pyqtSignal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        QTableView.__init__(self, parent)
        self.rt_delegate = RichTextDelegate(self)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setAlternatingRowColors(True)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setIconSize(QSize(24, 24))
        self.clicked.connect(self.show_details)
        self.doubleClicked.connect(self.select_index)
        self.setSortingEnabled(True)

    def show_results(self, results: list[Metadata]) -> None:
        self._model = ResultsModel(results, self)
        self.setModel(self._model)
        for i in self._model.HTML_COLS:
            self.setItemDelegateForColumn(i, self.rt_delegate)
        self.resizeRowsToContents()
        self.resizeColumnsToContents()
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        model = self.model()
        assert model is not None
        idx = model.index(0, 0)
        if idx.isValid() and model.rowCount() > 0:
            self.show_details(idx)
            sm = self.selectionModel()
            assert sm is not None
            sm.select(idx, QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows)

    def resize_delegate(self) -> None:
        self.rt_delegate.max_width = int(self.width() / 2.1)
        self.resizeColumnsToContents()

    def resizeEvent(self, e: QResizeEvent | None) -> None:
        ret = super().resizeEvent(e)
        self.resize_delegate()
        return ret

    def currentChanged(self, current: QModelIndex, previous: QModelIndex) -> None:
        ret = QTableView.currentChanged(self, current, previous)
        self.show_details(current)
        return ret

    def show_details(self, index: QModelIndex) -> None:
        f = rating_font()
        model = self.model()
        assert model is not None
        book = model.data(index, Qt.ItemDataRole.UserRole)
        parts = [
            '<center>',
            f'<h2>{book.title}</h2>',
            f'<div><i>{authors_to_string(book.authors)}</i></div>',
        ]
        if not book.is_null('series'):
            series = book.format_field('series')
            if series[1]:
                parts.append('<div>{}: {}</div>'.format(*series))
        if not book.is_null('rating'):
            style = f'style=\'font-family:"{f}"\''
            parts.append(f'<div {style}>{rating_to_stars(int(2 * book.rating))}</div>')
        parts.append('</center>')
        if book.identifiers:
            urls = urls_from_identifiers(book.identifiers)
            ids = [f'<a href="{url}">{name}</a>' for name, ign, ign, url in urls]
            if ids:
                parts.append('<div><b>{}:</b> {}</div><br>'.format(_('See at'), ', '.join(ids)))
        if book.tags:
            parts.append('<div>{}</div><div>\u00a0</div>'.format(', '.join(book.tags)))
        if book.comments:
            parts.append(comments_to_html(book.comments))

        self.show_details_signal.emit(''.join(parts))

    def select_index(self, index: QModelIndex) -> None:
        model = self.model()
        if model is None:
            return
        if not index.isValid():
            index = model.index(0, 0)
        book = model.data(index, Qt.ItemDataRole.UserRole)
        self.book_selected.emit(book)

    def get_result(self) -> None:
        self.select_index(self.currentIndex())

    def keyPressEvent(self, e: QKeyEvent | None) -> None:
        assert e is not None
        if e.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            ac = QAbstractItemView.CursorAction.MoveDown if e.key() == Qt.Key.Key_Right else QAbstractItemView.CursorAction.MoveUp
            index = self.moveCursor(ac, e.modifiers())
            if index.isValid() and index != self.currentIndex():
                m = self.selectionModel()
                assert m is not None
                m.select(
                    index,
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Current | QItemSelectionModel.SelectionFlag.Rows,
                )
                self.setCurrentIndex(index)
                e.accept()
                return
        return QTableView.keyPressEvent(self, e)


# }}}


class Comments(HTMLDisplay):  # {{{
    def __init__(self, parent: QWidget | None = None) -> None:
        HTMLDisplay.__init__(self, parent)
        self.setAcceptDrops(False)
        self.wait_timer = QTimer(self)
        self.wait_timer.timeout.connect(self.update_wait)
        self.wait_timer.setInterval(800)
        self.dots_count = 0
        self.anchor_clicked.connect(self.link_activated)

    def link_activated(self, url: QUrl) -> None:
        from calibre.gui2 import open_url

        if url.scheme() in {'http', 'https'}:
            open_url(url)

    def show_wait(self) -> None:
        self.dots_count = 0
        self.wait_timer.start()
        self.update_wait()

    def update_wait(self) -> None:
        self.dots_count += 1
        self.dots_count %= 10
        self.dots_count = self.dots_count or 1
        self.setHtml('<h2>' + _('Please wait') + '<br><span id="dots">{}</span></h2>'.format('.' * self.dots_count))

    def show_data(self, html: str) -> None:
        self.wait_timer.stop()

        def color_to_string(col: QColor) -> str:
            ans = '#000000'
            if col.isValid():
                col = col.toRgb()
                if col.isValid():
                    ans = str(col.name())
            return ans

        c = color_to_string(QApplication.palette().color(QPalette.ColorGroup.Normal, QPalette.ColorRole.WindowText))
        templ = f'''\
        <html>
            <head>
            <style type="text/css">
                body, td {{background-color: transparent; color: {c} }}
                a {{ text-decoration: none; }}
                div.description {{ margin-top: 0; padding-top: 0; text-indent: 0 }}
                table {{ margin-bottom: 0; padding-bottom: 0; }}
            </style>
            </head>
            <body>
            <div class="description">
            %s
            </div>
            </body>
        <html>
        '''
        self.setHtml(templ % html)


# }}}


class IdentifyWorker(Thread):  # {{{
    def __init__(
        self, log: Log, abort: Event, title: str | None, authors: Sequence[str] | None, identifiers: dict[str, str], caches: dict[str, object]
    ) -> None:
        Thread.__init__(self)
        self.daemon = True

        self.log, self.abort = log, abort
        self.title, self.authors, self.identifiers = (title, authors, identifiers)

        self.results: list[Metadata] = []
        self.error: str | None = None
        self.caches = caches

    def sample_results(self) -> list[Metadata]:
        m1 = Metadata('The Great Gatsby', ['Francis Scott Fitzgerald'])
        m2 = Metadata('The Great Gatsby - An extra long title to test resizing', ['F. Scott Fitzgerald'])
        m1.has_cached_cover_url = True
        m2.has_cached_cover_url = False
        m1.comments = 'Some comments ' * 10
        m1.tags = [f'tag{i}' for i in range(20)]
        m1.rating = 4.4
        m1.language = 'en'
        m2.language = 'fr'
        m1.pubdate = utcnow()
        m2.pubdate = fromordinal(1000000)
        m1.publisher = 'Publisher 1'
        m2.publisher = 'Publisher 2'

        return [m1, m2]

    def run(self) -> None:
        try:
            if DEBUG_DIALOG:
                self.results = self.sample_results()
            else:
                res = fork_job(
                    'calibre.ebooks.metadata.sources.worker',
                    'single_identify',
                    (self.title, self.authors, self.identifiers),
                    no_output=True,
                    abort=self.abort,
                    env=metadata_job_env(),
                )
                if res['result'] is None:
                    # The download was aborted by the user, so there are no results
                    self.results = []
                    return
                self.results, covers, caches, log_dump = res['result']
                self.results = [OPF(BytesIO(r), basedir=os.getcwd(), populate_spine=False).to_book_metadata() for r in self.results]
                for r, cov in zip(self.results, covers):
                    r.has_cached_cover_url = cov
                self.caches.update(caches)
                self.log.load(log_dump)
            for i, result in enumerate(self.results):
                result.gui_rank = i
        except WorkerError as e:
            self.error = force_unicode(e.orig_tb)
        except Exception:
            import traceback

            self.error = force_unicode(traceback.format_exc())


# }}}


class IdentifyWidget(QWidget):  # {{{
    rejected = pyqtSignal()
    results_found = pyqtSignal()
    book_selected = pyqtSignal(object, object)

    def __init__(self, log: Log, parent: QWidget | None = None) -> None:
        QWidget.__init__(self, parent)
        self.log = log
        self.abort = Event()
        self.caches: dict[str, object] = {}

        self.l = l = QVBoxLayout(self)

        names = ['<b>' + p.name + '</b>' for p in metadata_plugins(['identify']) if p.is_configured()]
        self.top = QLabel('<p>' + _('calibre is downloading metadata from: ') + ', '.join(names))
        self.top.setWordWrap(True)
        l.addWidget(self.top)

        self.splitter = s = QSplitter(self)
        s.setChildrenCollapsible(False)
        l.addWidget(s, 100)
        self.results_view = ResultsView(self)
        self.results_view.book_selected.connect(self.emit_book_selected)
        self.get_result = self.results_view.get_result
        s.addWidget(self.results_view)

        self.comments_view = Comments(self)
        s.addWidget(self.comments_view)
        s.setStretchFactor(0, 2)
        s.setStretchFactor(1, 1)

        self.results_view.show_details_signal.connect(self.comments_view.show_data)

        self.query = QLabel('download starting...')
        self.query.setWordWrap(True)
        self.query.setTextFormat(Qt.TextFormat.PlainText)
        l.addWidget(self.query)

        self.comments_view.show_wait()
        state = gprefs.get('metadata-download-identify-widget-splitter-state')
        if state is not None:
            s.restoreState(state)

    def save_state(self) -> None:
        gprefs['metadata-download-identify-widget-splitter-state'] = bytearray(self.splitter.saveState())

    def emit_book_selected(self, book: Metadata) -> None:
        self.book_selected.emit(book, self.caches)

    def start(self, title: str | None = None, authors: Sequence[str] | None = None, identifiers: dict[str, str] | None = None) -> None:
        if identifiers is None:
            identifiers = {}
        self.log.clear()
        self.log('Starting download')
        parts: list[str] = []
        simple_desc = ''
        if title:
            parts.append('title:' + title)
            simple_desc += _('Title: %s ') % title
        if authors:
            parts.append('authors:' + authors_to_string(authors))
            simple_desc += _('Authors: %s ') % authors_to_string(authors)
        if identifiers:
            x = ', '.join(f'{k}:{v}' for k, v in identifiers.items())
            parts.append(x)
            if 'isbn' in identifiers:
                simple_desc += 'ISBN: {}'.format(identifiers['isbn'])
        self.query.setText(simple_desc)
        self.log(str(self.query.text()))

        self.worker = IdentifyWorker(self.log, self.abort, title, authors, identifiers, self.caches)

        self.worker.start()

        QTimer.singleShot(50, self.poll_results)

    def poll_results(self) -> None:
        if self.abort.is_set():
            return
        if self.worker.is_alive():
            QTimer.singleShot(50, self.poll_results)
        else:
            self.process_results()

    def process_results(self) -> None:
        if self.worker.error is not None:
            error_dialog(
                self,
                _('Download failed'),
                _('Failed to download metadata. Click Show Details to see details'),
                show=True,
                det_msg=self.worker.error,
            )
            self.rejected.emit()
            return

        if not self.worker.results:
            log = ''.join(self.log.plain_text)
            error_dialog(
                self,
                _('No matches found'),
                '<p>'
                + _(
                    'Failed to find any books that '
                    'match your search. Try making the search <b>less '
                    "specific</b>. For example, use only the author's "
                    'last name and a single distinctive word from '
                    'the title.<p>To see the full log, click "Show details".'
                ),
                show=True,
                det_msg=log,
            )
            self.rejected.emit()
            return

        self.results_view.show_results(self.worker.results)
        self.results_found.emit()

    def cancel(self) -> None:
        self.abort.set()


# }}}


class CoverWorker(Thread):  # {{{
    def __init__(
        self, log: Log, abort: Event, title: str | None, authors: Sequence[str] | None, identifiers: dict[str, str], caches: dict[str, object]
    ) -> None:
        Thread.__init__(self, name='CoverWorker')
        self.daemon = True

        self.log, self.abort = log, abort
        self.title, self.authors, self.identifiers = (title, authors, identifiers)
        self.caches = caches

        self.rq: Queue[CoverResult] = Queue()
        self.error: str | None = None

    def fake_run(self) -> None:
        images = [
            'donate.png',
            'config.png',
            'column.png',
            'eject.png',
        ]
        time.sleep(2)
        for pl, im in zip(metadata_plugins(['cover']), images):
            self.rq.put((pl.name, 1, 1, 'png', I(im, data=True)))

    def run(self) -> None:
        try:
            if DEBUG_DIALOG:
                self.fake_run()
            else:
                self.run_fork()
        except WorkerError as e:
            self.error = force_unicode(e.orig_tb)
        except Exception:
            import traceback

            self.error = force_unicode(traceback.format_exc())

    def run_fork(self) -> None:
        with TemporaryDirectory('_single_metadata_download') as tdir:
            self.keep_going = True
            t = Thread(target=self.monitor_tdir, args=(tdir,))
            t.daemon = True
            t.start()

            try:
                res = fork_job(
                    'calibre.ebooks.metadata.sources.worker',
                    'single_covers',
                    (self.title, self.authors, self.identifiers, self.caches, tdir),
                    no_output=True,
                    abort=self.abort,
                    env=metadata_job_env(),
                )
                if res['result'] is not None:  # None when the download was aborted
                    self.log.append_dump(res['result'])
            finally:
                self.keep_going = False
                t.join()

    def scan_once(self, tdir: str, seen: set[str]) -> None:
        for x in list(os.listdir(tdir)):
            if x in seen:
                continue
            if x.endswith('.cover') and os.path.exists(os.path.join(tdir, x + '.done')):
                name = x.rpartition('.')[0]
                try:
                    plugin_name, width, height, fmt = name.split(',,')
                    width, height = int(width), int(height)
                    with open(os.path.join(tdir, x), 'rb') as f:
                        data = f.read()
                except Exception:
                    import traceback

                    traceback.print_exc()
                else:
                    seen.add(x)
                    self.rq.put((plugin_name, width, height, fmt, data))

    def monitor_tdir(self, tdir: str) -> None:
        seen: set[str] = set()
        while self.keep_going:
            time.sleep(1)
            self.scan_once(tdir, seen)
        # One last scan after the download process has ended
        self.scan_once(tdir, seen)


# }}}


class CoversModel(QAbstractListModel):  # {{{
    def __init__(self, current_cover: QPixmap | None, parent: QObject | None = None) -> None:
        QAbstractListModel.__init__(self, parent)

        if current_cover is None:
            ic = QIcon.ic('default_cover.png')
            current_cover = ic.pixmap(ic.availableSizes()[0])
        current_cover.setDevicePixelRatio(qapplication_or_fail().devicePixelRatio())

        self.blank = QIcon.ic('blank.png').pixmap(*CoverDelegate.ICON_SIZE)
        self.cc = current_cover
        self.reset_covers(do_reset=False)

    def reset_covers(self, do_reset: bool = True) -> None:
        self.covers: list[CoverItem] = [self.get_item(_('Current cover'), self.cc)]
        self.plugin_map: dict[Source, list[int]] = {}
        for i, plugin in enumerate(metadata_plugins(['cover'])):
            self.covers.append((plugin.name + '\n' + _('Searching...'), (self.blank), None, True))
            self.plugin_map[plugin] = [i + 1]

        if do_reset:
            self.beginResetModel(), self.endResetModel()

    def get_item(self, src: str, pmap: QPixmap, waiting: bool = False) -> CoverItem:
        sz = f'{pmap.width()}x{pmap.height()}'
        text = src + '\n' + sz
        scaled = pmap.scaled(
            int(CoverDelegate.ICON_SIZE[0] * pmap.devicePixelRatio()),
            int(CoverDelegate.ICON_SIZE[1] * pmap.devicePixelRatio()),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        scaled.setDevicePixelRatio(pmap.devicePixelRatio())
        return (text, (scaled), pmap, waiting)

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return len(self.covers)

    def data(self, index: QModelIndex, role: int | EllipsisType = ...) -> object:
        try:
            text, pmap, cover, waiting = self.covers[index.row()]
        except Exception:
            return None
        if role == Qt.ItemDataRole.DecorationRole:
            return pmap
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return text
        if role == Qt.ItemDataRole.UserRole:
            return waiting
        return None

    def plugin_for_index(self, index: QModelIndex | int) -> Source | None:
        row = index if isinstance(index, int) else index.row()
        for k, v in self.plugin_map.items():
            if row in v:
                return k

    def clear_failed(self) -> None:
        # Remove entries that are still waiting
        good: list[CoverItem] = []
        pmap: dict[Source, list[int]] = {}

        def keygen(x: CoverItem) -> int:
            pmap = x[2]
            if pmap is None:
                return 1
            return pmap.width() * pmap.height()

        dcovers = sorted(self.covers[1:], key=keygen, reverse=True)
        cmap = {i: self.plugin_for_index(i) for i in range(len(self.covers))}
        for i, x in enumerate(self.covers[0:1] + dcovers):
            if not x[-1]:
                good.append(x)
                plugin = cmap[i]
                if plugin is not None:
                    try:
                        pmap[plugin].append(len(good) - 1)
                    except KeyError:
                        pmap[plugin] = [len(good) - 1]
        self.covers = good
        self.plugin_map = pmap
        self.beginResetModel(), self.endResetModel()

    def pointer_from_index(self, index: QModelIndex | int) -> QPixmap | None:
        row = index if isinstance(index, int) else index.row()
        try:
            return self.covers[row][2]
        except IndexError:
            pass

    def index_from_pointer(self, pointer: QPixmap) -> QModelIndex:
        for r, (text, scaled, pmap, waiting) in enumerate(self.covers):
            if pointer == pmap:
                return self.index(r)
        return self.index(0)

    def load_pixmap(self, data: bytes) -> QPixmap:
        pmap = QPixmap()
        pmap.loadFromData(data)
        pmap.setDevicePixelRatio(qapplication_or_fail().devicePixelRatio())
        return pmap

    def update_result(self, plugin_name: str, width: int, height: int, data: bytes) -> None:
        if plugin_name.endswith('}'):
            # multi cover plugin
            plugin_name = plugin_name.partition('{')[0]
            plugin = [plugin for plugin in self.plugin_map if plugin.name == plugin_name]
            if not plugin:
                return
            plugin = plugin[0]
            last_row = max(self.plugin_map[plugin])
            pmap = self.load_pixmap(data)
            if pmap.isNull():
                return
            self.beginInsertRows(QModelIndex(), last_row, last_row)
            for rows in self.plugin_map.values():
                for i in range(len(rows)):
                    if rows[i] >= last_row:
                        rows[i] += 1
            self.plugin_map[plugin].insert(-1, last_row)
            self.covers.insert(last_row, self.get_item(plugin_name, pmap, waiting=False))
            self.endInsertRows()
        else:
            # single cover plugin
            idx = None
            for plugin, rows in self.plugin_map.items():
                if plugin.name == plugin_name:
                    idx = rows[0]
                    break
            if idx is None:
                return
            pmap = self.load_pixmap(data)
            if pmap.isNull():
                return
            self.covers[idx] = self.get_item(plugin_name, pmap, waiting=False)
            self.dataChanged.emit(self.index(idx), self.index(idx))

    def cover_pixmap(self, index: QModelIndex) -> QPixmap | None:
        row = index.row()
        if row > 0 and row < len(self.covers):
            pmap = self.covers[row][2]
            if pmap is not None and not pmap.isNull():
                return pmap


# }}}


class CoversView(QListView):  # {{{
    chosen = pyqtSignal()

    def __init__(self, current_cover: QPixmap | None, parent: QWidget | None = None) -> None:
        QListView.__init__(self, parent)
        self.book_id = getattr(parent, 'book_id', 0)
        self.m = CoversModel(current_cover, self)
        self.setModel(self.m)

        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setGridSize(QSize(190, 260))
        self.setIconSize(QSize(*CoverDelegate.ICON_SIZE))
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setViewMode(QListView.ViewMode.IconMode)

        self.delegate = CoverDelegate(self)
        self.setItemDelegate(self.delegate)
        self.delegate.needs_redraw.connect(self.redraw_spinners, type=Qt.ConnectionType.QueuedConnection)

        self.doubleClicked.connect(self.chosen, type=Qt.ConnectionType.QueuedConnection)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.show_context_menu)

    def redraw_spinners(self) -> None:
        m = self.model()
        assert m is not None
        for r in range(m.rowCount()):
            idx = m.index(r, 0)
            if bool(m.data(idx, Qt.ItemDataRole.UserRole)):
                m.dataChanged.emit(idx, idx)

    def select(self, num: int) -> None:
        model = self.model()
        assert model is not None
        current = model.index(num, 0)
        sm = self.selectionModel()
        assert sm is not None
        sm.select(current, QItemSelectionModel.SelectionFlag.SelectCurrent)

    def start(self) -> None:
        self.select(0)
        self.delegate.start_animation()

    def stop(self) -> None:
        self.delegate.stop_animation()

    def reset_covers(self) -> None:
        self.m.reset_covers()

    def clear_failed(self) -> None:
        pointer = self.m.pointer_from_index(self.currentIndex())
        self.m.clear_failed()
        if pointer is None:
            self.select(0)
        else:
            self.select(self.m.index_from_pointer(pointer).row())

    def show_context_menu(self, point: QPoint) -> None:
        idx = self.currentIndex()
        if idx and idx.isValid() and not idx.data(Qt.ItemDataRole.UserRole):
            m = QMenu(self)
            m.addAction(QIcon.ic('view.png'), _('View this cover at full size'), self.show_cover)
            m.addAction(QIcon.ic('edit-copy.png'), _('Copy this cover to clipboard'), self.copy_cover)
            m.addAction(QIcon.ic('save.png'), _('Save this cover to disk'), self.save_to_disk)
            if self.book_id:
                m.addAction(QIcon.ic('save.png'), _('Save this cover in the book extra files'), self.save_alternate_cover)
            m.exec(self.mapToGlobal(point))

    @property
    def current_pixmap(self) -> QPixmap | None:
        idx = self.currentIndex()
        m = self.m
        pmap = m.cover_pixmap(idx)
        if pmap is None and idx.row() == 0:
            pmap = m.cc
        return pmap

    def show_cover(self) -> None:
        pmap = self.current_pixmap
        if pmap is not None:
            from calibre.gui2.image_popup import ImageView

            d = ImageView(
                self,
                pmap,
                str(self.currentIndex().data(Qt.ItemDataRole.DisplayRole) or ''),
                geom_name='metadata_download_cover_popup_geom',
            )
            d(use_exec=True)

    def copy_cover(self) -> None:
        pmap = self.current_pixmap
        if pmap is not None:
            clipboard = QApplication.clipboard()
            assert clipboard is not None
            clipboard.setPixmap(pmap)

    def save_to_disk(self) -> None:
        pmap = self.current_pixmap
        if pmap:
            path = choose_save_file(
                self,
                'save-downloaded-cover-to-disk',
                _('Save cover image'),
                filters=[(_('Images'), ['jpg', 'jpeg', 'png', 'webp'])],
                all_files=False,
                initial_filename=COVER_FILE_NAME,
            )
            if path:
                save_image(pmap.toImage(), path)

    def save_alternate_cover(self) -> None:
        pmap = self.current_pixmap
        if pmap:
            from calibre.gui2.ui import get_gui

            db = get_gui(fail_if_absent=True).current_db.new_api
            existing = {x[0] for x in db.list_extra_files(self.book_id)}
            h, ext = os.path.splitext(COVER_FILE_NAME)
            template = f'{DATA_DIR_NAME}/{h}-{{:03d}}{ext}'
            for i in range(1, 1000):
                q = template.format(i)
                if q not in existing:
                    cdata = image_to_data(pmap.toImage())
                    db.add_extra_files(self.book_id, {q: BytesIO(cdata)}, replace=False, auto_rename=True)
                    break
            else:
                error_dialog(
                    self,
                    _('Too many covers'),
                    _('Could not save cover as there are too many existing covers'),
                    show=True,
                )
                return

    def keyPressEvent(self, e: QKeyEvent | None) -> None:
        assert e is not None
        if e.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return):
            self.chosen.emit()
            e.accept()
            return
        return QListView.keyPressEvent(self, e)


# }}}


class CoversWidget(QWidget):  # {{{
    chosen = pyqtSignal()
    finished = pyqtSignal()

    def __init__(self, log: Log, current_cover: QPixmap | None, parent: QWidget | None = None) -> None:
        QWidget.__init__(self, parent)
        self.log = log
        self.abort = Event()

        self.l = l = QGridLayout()
        self.setLayout(l)

        self.msg = QLabel()
        self.msg.setWordWrap(True)
        self.book_id = getattr(parent, 'book_id', 0)
        l.addWidget(self.msg, 0, 0)

        self.covers_view = CoversView(current_cover, self)
        self.covers_view.chosen.connect(self.chosen)
        l.addWidget(self.covers_view, 1, 0)
        self.continue_processing = True

    def reset_covers(self) -> None:
        self.covers_view.reset_covers()

    def start(self, book: Metadata, current_cover: QPixmap | None, title: str | None, authors: Sequence[str] | None, caches: dict[str, object]) -> None:
        self.continue_processing = True
        self.abort.clear()
        self.book, self.current_cover = book, current_cover
        self.title, self.authors = title, authors
        self.log('Starting cover download for:', book.title)
        self.log('Query:', title, authors, self.book.identifiers)
        self.msg.setText('<p>' + _('Downloading covers for <b>%s</b>, please wait...') % book.title)
        self.covers_view.start()

        self.worker = CoverWorker(self.log, self.abort, self.title, self.authors, book.identifiers, caches)
        self.worker.start()
        QTimer.singleShot(50, self.check)
        self.covers_view.setFocus(Qt.FocusReason.OtherFocusReason)

    def check(self) -> None:
        if self.worker.is_alive() and not self.abort.is_set():
            QTimer.singleShot(50, self.check)
            try:
                self.process_result(self.worker.rq.get_nowait())
            except Empty:
                pass
        else:
            self.process_results()

    def process_results(self) -> None:
        while self.continue_processing:
            try:
                self.process_result(self.worker.rq.get_nowait())
            except Empty:
                break

        if self.continue_processing:
            self.covers_view.clear_failed()

        if self.worker.error and self.worker.error.strip():
            error_dialog(
                self,
                _('Download failed'),
                _('Failed to download any covers, click "Show details" for details.'),
                det_msg=self.worker.error,
                show=True,
            )

        covers_model = self.covers_view.model()
        assert covers_model is not None
        num = covers_model.rowCount()
        if num < 2:
            txt = _('Could not find any covers for <b>%s</b>') % self.book.title
        elif num == 2:
            txt = _('Found a cover for {title}').format(title=self.title)
        else:
            txt = _('Found <b>{num}</b> covers for {title}. When the download completes, the covers will be sorted by size.').format(
                title=self.title, num=num - 1
            )
        self.msg.setText(txt)
        self.msg.setWordWrap(True)
        self.covers_view.stop()

        self.finished.emit()

    def process_result(self, result: CoverResult) -> None:
        if not self.continue_processing:
            return
        plugin_name, width, height, fmt, data = result
        cv_model = self.covers_view.m
        cv_model.update_result(plugin_name, width, height, data)

    def cleanup(self) -> None:
        self.covers_view.delegate.stop_animation()
        self.continue_processing = False

    def cancel(self) -> None:
        self.cleanup()
        self.abort.set()

    def cover_pixmap(self) -> QPixmap | None:
        idx = None
        sel_model = self.covers_view.selectionModel()
        assert sel_model is not None
        for i in sel_model.selectedIndexes():
            if i.isValid():
                idx = i
                break
        if idx is None:
            idx = self.covers_view.currentIndex()
        cv_model = self.covers_view.m
        return cv_model.cover_pixmap(idx)


# }}}


class LogViewer(QDialog):  # {{{
    def __init__(self, log: Log, parent: QWidget | None = None) -> None:
        QDialog.__init__(self, parent)
        self.log = log
        self.l = l = QVBoxLayout()
        self.setLayout(l)

        self.tb = QTextBrowser(self)
        l.addWidget(self.tb)

        self.bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        l.addWidget(self.bb)
        copy_button = self.bb.addButton(_('Copy to clipboard'), QDialogButtonBox.ButtonRole.ActionRole)
        assert copy_button is not None
        self.copy_button = copy_button
        copy_button.clicked.connect(self.copy_to_clipboard)
        copy_button.setIcon(QIcon.ic('edit-copy.png'))
        self.bb.rejected.connect(self.reject)
        self.bb.accepted.connect(self.accept)

        self.setWindowTitle(_('Download log'))
        self.setWindowIcon(QIcon.ic('debug.png'))
        self.resize(QSize(800, 400))

        self.keep_updating = True
        self.last_html: str | None = None
        self.finished.connect(self.stop)
        QTimer.singleShot(100, self.update_log)

        self.show()

    def copy_to_clipboard(self) -> None:
        clipboard = QApplication.clipboard()
        assert clipboard is not None
        clipboard.setText(''.join(self.log.plain_text))

    def stop(self, *args: object) -> None:
        self.keep_updating = False

    def update_log(self) -> None:
        if not self.keep_updating:
            return
        html = self.log.html
        if html != self.last_html:
            self.last_html = html
            self.tb.setHtml(f'<pre style="font-family:monospace">{html}</pre>')
        QTimer.singleShot(1000, self.update_log)


# }}}


class FullFetch(QDialog):  # {{{
    def __init__(self, current_cover: QPixmap | None = None, parent: QWidget | None = None) -> None:
        QDialog.__init__(self, parent)
        watch_for_browser_failures()
        self.current_cover = current_cover
        self.book_id = getattr(parent, 'book_id', 0)
        self.log = Log()
        self.book: Metadata | None = None
        self.cover_pixmap: QPixmap | None = None

        self.setWindowTitle(_('Downloading metadata...'))
        self.setWindowIcon(QIcon.ic('download-metadata.png'))

        self.stack = QStackedWidget()
        self.l = l = QVBoxLayout()
        self.setLayout(l)
        l.addWidget(self.stack)

        self.bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok)
        self.h = h = QHBoxLayout()
        l.addLayout(h)
        self.bb.rejected.connect(self.reject)
        self.bb.accepted.connect(self.accept)
        ok_button = self.bb.button(QDialogButtonBox.StandardButton.Ok)
        assert ok_button is not None
        self.ok_button = ok_button
        ok_button.setEnabled(False)
        ok_button.clicked.connect(self.ok_clicked)
        self.prev_button = pb = QPushButton(QIcon.ic('back.png'), _('&Back'), self)
        pb.clicked.connect(self.back_clicked)
        pb.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        log_button = self.bb.addButton(_('&View log'), QDialogButtonBox.ButtonRole.ActionRole)
        assert log_button is not None
        self.log_button = log_button
        log_button.clicked.connect(self.view_log)
        log_button.setIcon(QIcon.ic('debug.png'))
        self.prev_button.setVisible(False)
        h.addWidget(self.prev_button), h.addWidget(self.bb)

        self.identify_widget = IdentifyWidget(self.log, self)
        self.identify_widget.rejected.connect(self.reject)
        self.identify_widget.results_found.connect(self.identify_results_found)
        self.identify_widget.book_selected.connect(self.book_selected)
        self.stack.addWidget(self.identify_widget)

        self.covers_widget = CoversWidget(self.log, self.current_cover, parent=self)
        self.covers_widget.chosen.connect(self.ok_clicked)
        self.stack.addWidget(self.covers_widget)

        if not self.restore_geometry(gprefs, 'metadata_single_gui_geom'):
            self.resize(850, 600)
        self.finished.connect(self.cleanup)

    def view_log(self) -> None:
        self._lv = LogViewer(self.log, self)

    def book_selected(self, book: Metadata, caches: dict[str, object]) -> None:
        self.prev_button.setVisible(True)
        self.book = book
        self.stack.setCurrentIndex(1)
        self.log('\n\n')
        self.covers_widget.start(book, self.current_cover, self.title, self.authors, caches)
        ok_button = self.ok_button
        assert ok_button is not None
        ok_button.setFocus()

    def back_clicked(self) -> None:
        self.prev_button.setVisible(False)
        self.stack.setCurrentIndex(0)
        self.covers_widget.cancel()
        self.covers_widget.reset_covers()

    def accept(self) -> None:
        # Prevent the usual dialog accept mechanisms from working
        self.save_geometry(gprefs, 'metadata_single_gui_geom')
        self.identify_widget.save_state()
        if DEBUG_DIALOG:
            if self.stack.currentIndex() == 2:
                return QDialog.accept(self)
        elif self.stack.currentIndex() == 1:
            return QDialog.accept(self)

    def reject(self) -> None:
        self.save_geometry(gprefs, 'metadata_single_gui_geom')
        self.identify_widget.cancel()
        self.covers_widget.cancel()
        return QDialog.reject(self)

    def cleanup(self) -> None:
        self.covers_widget.cleanup()

    def identify_results_found(self) -> None:
        ok_button = self.ok_button
        assert ok_button is not None
        ok_button.setEnabled(True)

    def next_clicked(self, *args: object) -> None:
        self.save_geometry(gprefs, 'metadata_single_gui_geom')
        self.identify_widget.get_result()

    def ok_clicked(self, *args: object) -> None:
        self.cover_pixmap = self.covers_widget.cover_pixmap()
        if self.stack.currentIndex() == 0:
            self.next_clicked()
            return
        if DEBUG_DIALOG:
            if self.cover_pixmap is not None:
                self.w = QLabel()
                self.w.setPixmap(self.cover_pixmap)
                self.stack.addWidget(self.w)
                self.stack.setCurrentIndex(2)
        else:
            QDialog.accept(self)

    def start(self, title: str | None = None, authors: Sequence[str] | None = None, identifiers: dict[str, str] | None = None) -> int:
        if not confirm_camoufox_download(self.parentWidget(), ('identify', 'cover')):
            return QDialog.DialogCode.Rejected.value
        if identifiers is None:
            identifiers = {}
        self.title, self.authors = title, authors
        self.identify_widget.start(title=title, authors=authors, identifiers=identifiers)
        return self.exec()


# }}}


class CoverFetch(QDialog):  # {{{
    def __init__(self, current_cover: QPixmap | None = None, parent: QWidget | None = None) -> None:
        QDialog.__init__(self, parent)
        watch_for_browser_failures()
        self.current_cover = current_cover
        self.book_id = getattr(parent, 'book_id', 0)
        self.log = Log()
        self.cover_pixmap: QPixmap | None = None

        self.setWindowTitle(_('Downloading cover...'))
        self.setWindowIcon(QIcon.ic('default_cover.png'))

        self.l = l = QVBoxLayout()
        self.setLayout(l)

        self.covers_widget = CoversWidget(self.log, self.current_cover, parent=self)
        self.covers_widget.chosen.connect(self.accept)
        l.addWidget(self.covers_widget)

        self.resize(850, 600)

        self.finished.connect(self.cleanup)

        self.bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok)
        l.addWidget(self.bb)
        log_button = self.bb.addButton(_('&View log'), QDialogButtonBox.ButtonRole.ActionRole)
        assert log_button is not None
        self.log_button = log_button
        log_button.clicked.connect(self.view_log)
        log_button.setIcon(QIcon.ic('debug.png'))
        self.bb.rejected.connect(self.reject)
        self.bb.accepted.connect(self.accept)
        self.restore_geometry(gprefs, 'single-cover-fetch-dialog-geometry')

    def cleanup(self) -> None:
        self.covers_widget.cleanup()

    def reject(self) -> None:
        self.save_geometry(gprefs, 'single-cover-fetch-dialog-geometry')
        self.covers_widget.cancel()
        return QDialog.reject(self)

    def accept(self, *args: object) -> None:
        self.save_geometry(gprefs, 'single-cover-fetch-dialog-geometry')
        self.cover_pixmap = self.covers_widget.cover_pixmap()
        QDialog.accept(self)

    def start(self, title: str | None, authors: Sequence[str] | None, identifiers: dict[str, str]) -> int:
        if not confirm_camoufox_download(self.parentWidget(), ('cover',)):
            return QDialog.DialogCode.Rejected.value
        book = Metadata(title, authors)
        book.identifiers = identifiers
        self.covers_widget.start(book, self.current_cover, title, authors, {})
        return self.exec()

    def view_log(self) -> None:
        self._lv = LogViewer(self.log, self)


# }}}

if __name__ == '__main__':
    from calibre.gui2 import Application

    DEBUG_DIALOG = True
    app = Application([])
    d = FullFetch()
    d.start(title='great gatsby', authors=['fitzgerald'], identifiers={})
