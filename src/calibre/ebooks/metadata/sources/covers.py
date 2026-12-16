#!/usr/bin/env python
# vim:fileencoding=UTF-8:ts=4:sw=4:sta:et:sts=4:ai
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

from __future__ import absolute_import, division, print_function, unicode_literals

import time
from io import StringIO
from threading import Event, Thread
from typing import TYPE_CHECKING

from calibre.customize.ui import metadata_plugins
from calibre.ebooks.metadata.sources.base import create_log
from calibre.ebooks.metadata.sources.prefs import msprefs
from calibre.utils.img import image_from_data, image_to_data, remove_borders_from_image, save_cover_data_to
from calibre.utils.imghdr import identify
from calibre.utils.localization import _
from polyglot.queue import Empty, Queue

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from calibre.ebooks.metadata.sources.base import CoverQueue, Identifiers, Source
    from calibre.utils.logging import Log

#: (plugin, width, height, image format, image data)
type CoverResult = tuple[Source, int, int, str | None, bytes]


class Worker(Thread):
    def __init__(
        self,
        plugin: Source,
        abort: Event,
        title: str | None,
        authors: Sequence[str] | None,
        identifiers: Identifiers,
        timeout: float,
        rq: CoverQueue,
        get_best_cover: bool = False,
    ) -> None:
        Thread.__init__(self)
        self.daemon = True

        self.plugin = plugin
        self.abort = abort
        self.get_best_cover = get_best_cover
        self.buf = StringIO()
        self.log = create_log(self.buf)
        self.title, self.authors, self.identifiers = (title, authors, identifiers)
        self.timeout, self.rq = timeout, rq
        self.time_spent: float | None = None

    def run(self) -> None:
        start_time = time.time()
        if not self.abort.is_set():
            try:
                if self.plugin.can_get_multiple_covers:
                    self.plugin.download_cover(
                        self.log,
                        self.rq,
                        self.abort,
                        title=self.title,
                        authors=self.authors,
                        get_best_cover=self.get_best_cover,
                        identifiers=self.identifiers,
                        timeout=self.timeout,
                    )
                else:
                    self.plugin.download_cover(
                        self.log,
                        self.rq,
                        self.abort,
                        title=self.title,
                        authors=self.authors,
                        identifiers=self.identifiers,
                        timeout=self.timeout,
                    )
            except Exception:
                self.log.exception('Failed to download cover from', self.plugin.name)
        self.time_spent = time.time() - start_time


def is_worker_alive(workers: Iterable[Worker]) -> bool:
    return any(w.is_alive() for w in workers)


def process_result(log: Log, result: tuple[Source, bytes]) -> CoverResult | None:
    plugin, data = result
    try:
        if getattr(plugin, 'auto_trim_covers', False):
            img = image_from_data(data)
            nimg = remove_borders_from_image(img)
            if nimg is not img:
                data = image_to_data(nimg)
        fmt, width, height = identify(data)
        if width < 0 or height < 0:
            raise ValueError('Could not read cover image dimensions')
        if width < 50 or height < 50:
            raise ValueError('Image too small')
        data = save_cover_data_to(data)
    except Exception:
        log.exception('Invalid cover from', plugin.name)
        return None
    return (plugin, width, height, fmt, data)


def run_download(
    log: Log,
    results: Queue[CoverResult],
    abort: Event,
    title: str | None = None,
    authors: Sequence[str] | None = None,
    identifiers: Identifiers | None = None,
    timeout: float = 30,
    get_best_cover: bool = False,
    allowed_plugins: Collection[str] | None = None,
) -> None:
    """
    Run the cover download, putting results into the queue :param:`results`.
    If allowed_plugins is not None, only the cover sources with those names
    are used.

    Each result is a tuple of the form:

        (plugin, width, height, fmt, bytes)

    """
    if identifiers is None:
        identifiers = {}
    if title == _('Unknown'):
        title = None
    if authors == [_('Unknown')]:
        authors = None

    from calibre.ebooks.metadata.sources.identify import wait_after_first_result

    plugins = [p for p in metadata_plugins(['cover']) if p.is_configured() and (allowed_plugins is None or p.name in allowed_plugins)]

    rq: CoverQueue = Queue()
    workers = [Worker(p, abort, title, authors, identifiers, timeout, rq, get_best_cover=get_best_cover) for p in plugins]
    for w in workers:
        w.start()

    first_result_at = None
    wait_time = msprefs['wait_after_first_cover_result']
    found_results: dict[Source, CoverResult] = {}

    start_time = time.time()  # Use a global timeout to workaround misbehaving plugins that hang
    while time.time() - start_time < 301:
        time.sleep(0.1)
        try:
            x = rq.get_nowait()
            result = process_result(log, x)
            if result is not None:
                results.put(result)
                found_results[result[0]] = result
                if first_result_at is None:
                    first_result_at = time.time()
        except Empty:
            pass

        if not is_worker_alive(workers):
            break

        if first_result_at is not None and all(time.time() - first_result_at > wait_after_first_result(w.plugin, wait_time) for w in workers if w.is_alive()):
            log('Not waiting for any more results')
            abort.set()

        if abort.is_set():
            break

    while True:
        try:
            x = rq.get_nowait()
            result = process_result(log, x)
            if result is not None:
                results.put(result)
                found_results[result[0]] = result
        except Empty:
            break

    for w in workers:
        wlog = w.buf.getvalue().strip()
        log('\n' + '*' * 30, w.plugin.name, 'Covers', '*' * 30)
        log('Request extra headers:', w.plugin.browser.addheaders)
        if w.plugin in found_results:
            result = found_results[w.plugin]
            log('Downloaded cover:', '%dx%d' % (result[1], result[2]))
        else:
            log('Failed to download valid cover')
        if w.time_spent is None:
            log('Download aborted')
        else:
            log('Took', w.time_spent, 'seconds')
        if wlog:
            log(wlog)
        log('\n' + '*' * 80)


def download_cover(
    log: Log,
    title: str | None = None,
    authors: Sequence[str] | None = None,
    identifiers: Identifiers | None = None,
    timeout: float = 30,
    allowed_plugins: Collection[str] | None = None,
) -> CoverResult | None:
    '''
    Synchronous cover download. Returns the "best" cover as per user
    prefs/cover resolution. If allowed_plugins is not None, only the cover
    sources with those names are used.

    Returned cover is a tuple: (plugin, width, height, fmt, data)

    Returns None if no cover is found.
    '''
    if identifiers is None:
        identifiers = {}
    rq: Queue[CoverResult] = Queue()
    abort = Event()

    run_download(log, rq, abort, title=title, authors=authors, identifiers=identifiers, timeout=timeout, get_best_cover=True, allowed_plugins=allowed_plugins)

    results: list[CoverResult] = []

    while True:
        try:
            results.append(rq.get_nowait())
        except Empty:
            break

    cp = msprefs['cover_priorities']

    def keygen(result: CoverResult) -> tuple[int, float]:
        plugin, width, height, fmt, data = result
        return (cp.get(plugin.name, 1), 1 / (width * height))

    results.sort(key=keygen)

    return results[0] if results else None
