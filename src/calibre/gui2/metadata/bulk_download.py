#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

import os
import shutil
import time
from threading import Thread
from typing import TYPE_CHECKING, cast

from qt.core import QDialog, QDialogButtonBox, QGridLayout, QIcon, QLabel, Qt

from calibre.ebooks.metadata.opf2 import metadata_to_opf
from calibre.gui2.threaded_jobs import ThreadedJob
from calibre.ptempfile import PersistentTemporaryDirectory, PersistentTemporaryFile
from calibre.startup import connect_lambda
from calibre.utils.ipc.simple_worker import WorkerError, fork_job
from calibre.utils.localization import _, ngettext

if TYPE_CHECKING:
    import datetime
    from collections.abc import Callable, Collection, Iterable, Sequence
    from queue import Queue
    from threading import Event
    from typing import BinaryIO

    from qt.core import QWidget

    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.ui import Main
    from calibre.utils.logging import GUILog

    type DownloadResult = tuple[bool, set[int], str, str, set[int], set[int], dict[int, str], dict[int, datetime.datetime | None], bool]

# Start download {{{


class Job(ThreadedJob):
    ignore_html_details = True
    metadata_and_covers: tuple[bool, bool]
    download_debug_log: str

    def consolidate_log(self) -> None:
        log = self.log
        assert log is not None
        self.consolidated_log = log.plain_text
        self.log = None

    def read_consolidated_log(self) -> str:
        assert self.consolidated_log is not None
        return self.consolidated_log

    @property
    def details(self) -> str:
        if self.consolidated_log is None:
            log = self.log
            assert log is not None
            return log.plain_text
        return self.read_consolidated_log()

    @property
    def log_file(self) -> BinaryIO:
        return open(self.download_debug_log, 'rb')


def show_config(parent: QWidget | None) -> None:
    from calibre.gui2.preferences import show_config_widget
    from calibre.gui2.ui import get_gui

    show_config_widget('Sharing', 'Metadata download', parent=parent, gui=get_gui(), never_shutdown=True)


class ConfirmDialog(QDialog):
    def __init__(self, ids: Sequence[int], parent: QWidget | None) -> None:
        QDialog.__init__(self, parent)
        self.setWindowTitle(_('Schedule download?'))
        self.setWindowIcon(QIcon.ic('download-metadata.png'))

        l = self.l = QGridLayout()
        self.setLayout(l)

        i = QLabel(self)
        i.setPixmap(QIcon.ic('download-metadata.png').pixmap(128, 128))
        l.addWidget(i, 0, 0)
        t = ngettext(
            'The download of metadata for the <b>selected book</b> will run in the background. Proceed?',
            'The download of metadata for the <b>{} selected books</b> will run in the background. Proceed?',
            len(ids),
        ).format(len(ids))

        t = QLabel(
            '<p>'
            + t
            + '<p>'
            + _('You can monitor the progress of the download by clicking the rotating spinner in the bottom right corner.')
            + '<p>'
            + _('When the download completes you will be asked for confirmation before calibre applies the downloaded metadata.')
        )
        t.setWordWrap(True)
        l.addWidget(t, 0, 1)
        l.setColumnStretch(0, 1)
        l.setColumnStretch(1, 100)

        self.identify = self.covers = True
        self.bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.bb.rejected.connect(self.reject)
        b = self.bb.addButton(_('Download only &metadata'), QDialogButtonBox.ButtonRole.AcceptRole)
        assert b is not None
        b.clicked.connect(self.only_metadata)
        b.setIcon(QIcon.ic('edit_input.png'))
        b = self.bb.addButton(_('Download only &covers'), QDialogButtonBox.ButtonRole.AcceptRole)
        assert b is not None
        b.clicked.connect(self.only_covers)
        b.setIcon(QIcon.ic('default_cover.png'))
        b = self.b = self.bb.addButton(_('&Configure download'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('config.png'))
        connect_lambda(b.clicked, self, lambda self: show_config(self))  # ruff: ignore[unnecessary-lambda]
        l.addWidget(self.bb, 1, 0, 1, 2)
        b = self.bb.addButton(_('Download &both'), QDialogButtonBox.ButtonRole.AcceptRole)
        assert b is not None
        b.clicked.connect(self.accept)
        b.setDefault(True)
        b.setAutoDefault(True)
        b.setIcon(QIcon.ic('ok.png'))

        self.resize(self.sizeHint())
        b.setFocus(Qt.FocusReason.OtherFocusReason)

    def only_metadata(self) -> None:
        self.covers = False
        self.accept()

    def only_covers(self) -> None:
        self.identify = False
        self.accept()


def split_jobs(ids: Iterable[int], batch_size: int = 100) -> list[list[int]]:
    ans = []
    ids = list(ids)
    while ids:
        jids = ids[:batch_size]
        ans.append(jids)
        ids = ids[batch_size:]
    return ans


def start_download(gui: Main, ids: Sequence[int], callback: Callable[[ThreadedJob], object], ensure_fields: Collection[str] | None = None) -> None:
    from calibre.gui2.metadata.single_download import confirm_camoufox_download, watch_for_browser_failures

    watch_for_browser_failures()
    d = ConfirmDialog(ids, gui)
    ret = d.exec()
    d_b = d.b
    assert d_b is not None
    d_b.clicked.disconnect()
    if ret != QDialog.DialogCode.Accepted:
        return
    capabilities = [c for c, wanted in (('identify', d.identify), ('cover', d.covers)) if wanted]
    if not confirm_camoufox_download(gui, capabilities):
        return
    tf = PersistentTemporaryFile('_metadata_bulk.log')
    tf.close()

    job = Job(
        'metadata bulk download',
        ngettext('Download metadata for one book', 'Download metadata for {} books', len(ids)).format(len(ids)),
        download,
        (ids, tf.name, gui.current_db, d.identify, d.covers, ensure_fields),
        {},
        callback,
    )
    job.metadata_and_covers = (d.identify, d.covers)
    job.download_debug_log = tf.name
    gui.job_manager.run_threaded_job(job)
    gui.status_bar.show_message(_('Metadata download started'), 3000)


# }}}


def get_job_details(job: ThreadedJob) -> tuple[bool, set[int], str, str, set[int], set[int], bool, str, dict[int, datetime.datetime | None]]:
    (aborted, good_ids, tdir, log_file, failed_ids, failed_covers, title_map, lm_map, all_failed) = cast('DownloadResult', job.result)
    det_msg = []
    for i in failed_ids | failed_covers:
        title = title_map[i]
        if i in failed_ids:
            title += ' ' + _('(Failed metadata)')
        if i in failed_covers:
            title += ' ' + _('(Failed cover)')
        det_msg.append(title)
    det_msg = '\n'.join(det_msg)
    return (aborted, good_ids, tdir, log_file, failed_ids, failed_covers, all_failed, det_msg, lm_map)


class HeartBeat:
    CHECK_INTERVAL = 300  # seconds
    ''' Check that the file count in tdir changes every five minutes '''

    def __init__(self, tdir: str) -> None:
        self.tdir = tdir
        self.last_count = len(os.listdir(self.tdir))
        self.last_time = time.time()

    def __call__(self) -> bool:
        if time.time() - self.last_time > self.CHECK_INTERVAL:
            c = len(os.listdir(self.tdir))
            if c == self.last_count:
                return False
            self.last_count = c
            self.last_time = time.time()
        return True


class Notifier(Thread):
    def __init__(self, notifications: Queue[tuple[float, str]], title_map: dict[int, str], tdir: str, total: int) -> None:
        Thread.__init__(self)
        self.daemon = True
        self.notifications, self.title_map = notifications, title_map
        self.tdir, self.total = tdir, total
        self.seen: set[int] = set()
        self.keep_going = True

    def run(self) -> None:
        while self.keep_going:
            try:
                names = os.listdir(self.tdir)
            except Exception:
                pass
            else:
                for x in names:
                    if x.endswith('.log'):
                        try:
                            book_id = int(x.partition('.')[0])
                        except Exception:
                            continue
                        if book_id not in self.seen and book_id in self.title_map:
                            self.seen.add(book_id)
                            self.notifications.put((
                                float(len(self.seen)) / self.total,
                                _('Processed %s') % self.title_map[book_id],
                            ))
            time.sleep(1)


def download(
    all_ids: Sequence[int],
    tf: str,
    db: LibraryDatabase,
    do_identify: bool,
    covers: bool,
    ensure_fields: Collection[str] | None,
    log: GUILog | None = None,
    abort: Event | None = None,
    notifications: Queue[tuple[float, str]] | None = None,
) -> DownloadResult:
    batch_size = 10
    batches = split_jobs(all_ids, batch_size=batch_size)
    tdir = PersistentTemporaryDirectory('_metadata_bulk')
    heartbeat = HeartBeat(tdir)

    failed_ids: set[int] = set()
    failed_covers: set[int] = set()
    title_map: dict[int, str] = {}
    lm_map: dict[int, datetime.datetime | None] = {}
    ans: set[int] = set()
    all_failed = True
    aborted = False
    count = 0
    assert notifications is not None
    notifier = Notifier(notifications, title_map, tdir, len(all_ids))
    notifier.start()
    assert abort is not None
    assert log is not None

    from calibre.gui2.metadata.single_download import metadata_job_env

    env = metadata_job_env()
    try:
        for ids in batches:
            if abort.is_set():
                log.error('Aborting...')
                break
            metadata = {i: db.get_metadata(i, index_is_id=True, get_user_categories=False) for i in ids}
            for i in ids:
                title_map[i] = metadata[i].title
                lm_map[i] = metadata[i].last_modified
            metadata = {i: metadata_to_opf(mi, default_lang='und') for i, mi in metadata.items()}
            try:
                ret = fork_job(
                    'calibre.ebooks.metadata.sources.worker',
                    'main',
                    (do_identify, covers, metadata, ensure_fields, tdir),
                    abort=abort,
                    heartbeat=heartbeat,
                    no_output=True,
                    env=env,
                )
            except WorkerError as e:
                if e.orig_tb:
                    raise Exception('Failed to download metadata. Original traceback: \n\n' + e.orig_tb)
                raise
            count += batch_size

            fids, fcovs, allf = ret['result']
            if not allf:
                all_failed = False
            failed_ids = failed_ids.union(fids)
            failed_covers = failed_covers.union(fcovs)
            ans = ans.union(set(ids) - fids)
            for book_id in ids:
                lp = os.path.join(tdir, f'{book_id}.log')
                if os.path.exists(lp):
                    with open(tf, 'ab') as dest, open(lp, 'rb') as src:
                        dest.write(('\n' + '#' * 20 + f' Log for {title_map[book_id]} ' + '#' * 20 + '\n').encode('utf-8'))
                        shutil.copyfileobj(src, dest)

        if abort.is_set():
            aborted = True
        log(f'Download complete, with {len(failed_ids)} failures')
        return (aborted, ans, tdir, tf, failed_ids, failed_covers, title_map, lm_map, all_failed)
    finally:
        notifier.keep_going = False
