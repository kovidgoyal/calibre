#!/usr/bin/env python
# License: GPLv3 Copyright: 2025, Kovid Goyal <kovid at kovidgoyal.net>

import os
import subprocess
import sys
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import closing, suppress
from math import ceil
from multiprocessing import Pipe
from operator import itemgetter
from queue import Queue
from threading import Event, Thread
from time import monotonic
from typing import TYPE_CHECKING, Self

from lxml import etree

from calibre import detect_ncpus
from calibre.constants import iswindows
from calibre.ebooks.oeb.iterator.book import extract_book
from calibre.ebooks.oeb.polish.container import Container as ContainerBase
from calibre.ebooks.oeb.polish.parsing import decode_xml, parse
from calibre.ebooks.oeb.polish.pretty import NON_NAMESPACED_BLOCK_TAGS
from calibre.ebooks.oeb.polish.toc import get_toc
from calibre.ebooks.oeb.polish.utils import fixed_layout_data
from calibre.ptempfile import TemporaryDirectory, override_base_dir
from calibre.utils.cleantext import clean_xml_chars
from calibre.utils.ipc import eintr_retry_call
from calibre.utils.logging import DevNull
from calibre_extensions.speedup import barename, get_num_of_significant_chars

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from unittest import TestCase

    from lxml.etree import _Element

if iswindows:
    from multiprocessing.connection import PipeConnection as Connection
else:
    from multiprocessing.connection import Connection


class SimpleContainer(ContainerBase):
    tweak_mode = True


def count_pages_pdf(pathtoebook: str) -> int:
    from calibre.utils.podofo import get_page_count

    try:
        return get_page_count(pathtoebook)
    except Exception:
        from calibre.ebooks.metadata.pdf import get_tools
        from calibre.ebooks.pdf.pdftohtml import creationflags

        pdfinfo = get_tools()[0]
        with open(pathtoebook, 'rb') as f:
            for line in subprocess.check_output([pdfinfo, '-'], stdin=f, creationflags=creationflags).decode().splitlines():
                field, rest = line.partition(':')[::2]
                if field == 'Pages':
                    return int(rest.strip())
    return 0


def fname_ok_cb(fname: str) -> bool:
    from calibre.ebooks.metadata.archive import fname_ok
    from calibre.libunzip import comic_exts

    return fname_ok(fname) and fname.rpartition('.')[-1].lower() in comic_exts


def count_pages_cbz(pathtoebook: str) -> int:
    from calibre.utils.zipfile import ZipFile

    with closing(ZipFile(pathtoebook)) as zf:
        return sum(1 for _ in filter(fname_ok_cb, zf.namelist()))


def count_pages_cbr(pathtoebook: str) -> int:
    from calibre.ebooks.metadata.archive import RAR

    with closing(RAR(pathtoebook)) as zf:
        return sum(1 for _ in filter(fname_ok_cb, zf.namelist()))


def count_pages_cb7(pathtoebook: str) -> int:
    from calibre.ebooks.metadata.archive import SevenZip

    with closing(SevenZip(pathtoebook)) as zf:
        return sum(1 for _ in filter(fname_ok_cb, zf.namelist()))


def get_length(root: etree.Element) -> int:
    "Used for position/length display in the viewer"
    return max(CHARS_PER_PAGE, get_line_count(root) * CHARS_PER_LINE)


CHARS_PER_LINE = 70
LINES_PER_PAGE = 36
CHARS_PER_PAGE = CHARS_PER_LINE * LINES_PER_PAGE

head_map = {
    'h1': (30, 2),
    'h2': (40, 2),
    'h3': (50, 2),
    'h4': (60, 2),
    'h5': (70, 2),
    'h6': (70, 1),
}
default_head_map_value = CHARS_PER_LINE, 0
blocks = frozenset(NON_NAMESPACED_BLOCK_TAGS) - {'img', 'video'}
blocks |= frozenset({x.upper() for x in blocks})


def count_char(root: etree.Element) -> int:
    stack: list[etree.Element] = [root]
    append, pop = stack.append, stack.pop
    ans = 0
    while stack:
        node = pop()
        ans += get_num_of_significant_chars(node)
        for elem in node.iterchildren():
            if not isinstance(elem.tag, str) or barename(elem.tag) not in blocks:
                append(elem)
    return ans


def count_line(block_elem: etree.Element) -> int:
    tag = block_elem.tag
    assert isinstance(tag, str)
    char_num, line_margin = head_map.get(barename(tag), default_head_map_value)
    ans = ceil(count_char(block_elem) / char_num)
    if ans > 0:
        ans += line_margin
    return ans


def get_line_count(document_root: etree.Element) -> int:
    """Emulate lines rendering of the content to return the page count."""
    ans = 0
    # Visits every non-block tag twice and every other tag once
    for elem in document_root.iterdescendants('*'):
        assert isinstance(elem.tag, str)
        if barename(elem.tag) in blocks:
            ans += count_line(elem)
    return ans


def get_page_count(root: etree.Element) -> int:
    return max(1, ceil(get_line_count(root) / LINES_PER_PAGE))


def calculate_number_of_workers(names: Sequence[str], in_process_container: ContainerBase, max_workers: int) -> int:
    num_workers = min(detect_ncpus(), len(names))
    if max_workers:
        num_workers = min(num_workers, max_workers)
    if num_workers > 1:
        if len(names) < 3 or sum(os.path.getsize(in_process_container.name_path_map[n]) for n in names) < 128 * 1024:
            num_workers = 1
    return num_workers


def decode(data: bytes) -> str:
    html, _ = decode_xml(data, normalize_to_nfc=True)
    return html


def parse_xhtml(path: str) -> _Element:
    with open(path, 'rb') as f:
        data = f.read()
    return parse(data, log=DevNull(), decoder=decode, force_html5_parse=False)


def process(path: str) -> int:
    root = parse_xhtml(path)
    return get_page_count(root)


def count_pages_oeb(pathtoebook: str, tdir: str, executor: Executor | None = None) -> int:
    nulllog = DevNull()
    book_fmt, opfpath, input_fmt = extract_book(pathtoebook, tdir, log=nulllog, only_input_plugin=True)
    container = SimpleContainer(tdir, opfpath, nulllog)
    spine = {name for name, is_linear in container.spine_names}
    if fixed_layout_data(container):
        return len(spine)
    tocobj = get_toc(container, verify_destinations=False)
    if page_list := getattr(tocobj, 'page_list', ()):
        uniq_page_numbers = frozenset(map(itemgetter('pagenum'), page_list))
        if len(uniq_page_numbers) > 50:
            return len(uniq_page_numbers)
    paths = {container.get_file_path_for_processing(name, allow_modification=False) for name in spine}
    paths = {p for p in paths if os.path.isfile(p)}

    if executor is None:
        with ThreadPoolExecutor() as executor:
            return sum(executor.map(process, paths))
    return sum(executor.map(process, paths))


def count_pages_txt(pathtoebook: str) -> int:
    from calibre.ebooks.conversion.plugins.txt_input import decode_txt, detect_txt_encoding

    with open(pathtoebook, 'rb') as f:
        raw = f.read()
    enc = detect_txt_encoding(raw)
    if not enc or enc == 'ascii':
        enc = 'utf-8'
    try:
        text = decode_txt(raw, enc, autodetected=True)
    except LookupError:
        text = decode_txt(raw, 'utf-8')
    e = etree.Element('r')
    e.tail = clean_xml_chars(text)
    return ceil(get_num_of_significant_chars(e) / CHARS_PER_PAGE)


def count_pages(pathtoebook: str, executor: Executor | None = None) -> int:
    ext = pathtoebook.rpartition('.')[-1].lower()
    match ext:
        case 'pdf':
            return count_pages_pdf(pathtoebook)
        case 'cbz':
            return count_pages_cbz(pathtoebook)
        case 'cbr':
            return count_pages_cbr(pathtoebook)
        case 'cb7':
            return count_pages_cb7(pathtoebook)
        case 'txt' | 'text' | 'md' | 'textile' | 'markdown':
            return count_pages_txt(pathtoebook)
        case _:
            with TemporaryDirectory() as tdir:
                return count_pages_oeb(pathtoebook, tdir, executor=executor)


class PageCountTimeout(TimeoutError):
    pass


class PageCountAborted(Exception):
    pass


def timeout_for_file(path: str) -> float:
    "Generous per-book time limit, scaled by file size, so that pathological books cannot block counting forever"
    try:
        sz = os.path.getsize(path)
    except OSError:
        sz = 0
    return 120 + 20 * sz / (1024 * 1024)


class Server:
    ALGORITHM = 4

    def __init__(self, max_jobs_per_worker: int = 2048) -> None:
        self.worker: subprocess.Popen | None = None
        self.tasks_run_by_worker = 0
        self.max_jobs_per_worker = max_jobs_per_worker

    def ensure_worker(self) -> None:
        if self.worker is not None:
            if self.tasks_run_by_worker < self.max_jobs_per_worker:
                return
            self.shutdown_worker()
        self.read_pipe, write_pipe = Pipe(False)
        with write_pipe:
            cmd = f'from calibre.library.page_count import worker_main; worker_main({write_pipe.fileno()})'
            from calibre.utils.ipc.simple_worker import start_pipe_worker

            self.worker = start_pipe_worker(cmd, pass_fds=(write_pipe.fileno(),), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.tasks_run_by_worker = 0

    def shutdown_worker(self, kill: bool = False) -> None:
        if self.worker is not None:
            w, self.worker = self.worker, None
            self.read_pipe.close()
            w_stdin = w.stdin
            assert w_stdin is not None
            with suppress(OSError):
                w_stdin.close()
            if not kill:
                with suppress(subprocess.TimeoutExpired):
                    w.wait(1)
            if w.returncode is None:
                w.kill()
                w.wait()

    def count_pages(self, path: str, timeout: float | None = None, abort: Callable[[], bool] | None = None) -> int | tuple[str, str]:
        """
        Count pages in the specified file. If timeout is not None and counting
        takes longer than timeout seconds, the worker is killed and
        PageCountTimeout is raised. If abort is specified, it is called
        periodically and if it returns True the worker is killed and
        PageCountAborted is raised.
        """
        self.ensure_worker()
        encoded_path = path.encode().hex() + os.linesep
        worker = self.worker
        assert worker is not None
        stdin = worker.stdin
        assert stdin is not None
        try:
            stdin.write(encoded_path.encode())
            stdin.flush()
            self.tasks_run_by_worker += 1
            deadline = None if timeout is None else monotonic() + timeout
            while True:
                if abort is not None and abort():
                    raise PageCountAborted(f'Counting pages in {path} was aborted')
                wait_for = 0.1
                if deadline is not None:
                    if (remaining := deadline - monotonic()) <= 0:
                        raise PageCountTimeout(f'Counting pages in {path} took longer than {timeout:.1f} seconds')
                    wait_for = min(wait_for, remaining)
                if self.read_pipe.poll(wait_for):
                    break
                if worker.poll() is not None:
                    raise ChildProcessError(f'Page counting worker process exited with code: {worker.returncode}')
            return eintr_retry_call(self.read_pipe.recv)
        except BaseException:
            self.shutdown_worker(kill=True)
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *a: object) -> None:
        self.shutdown_worker()


def read_requests(requests: Queue[str | None], busy: Event, stdin_closed: Event) -> None:
    # Read requests in a thread so that if the parent process dies while we
    # are busy counting pages, we exit immediately rather than lingering as an
    # orphan until counting finishes. Temporary files are cleaned up by
    # safe_atexit even on abrupt exit.
    for line in sys.stdin:
        requests.put(line)
    # The main thread sets busy before checking stdin_closed and we set
    # stdin_closed before checking busy, so at least one of us notices the
    # parent has gone away.
    stdin_closed.set()
    requests.put(None)
    if busy.is_set():
        os._exit(0)


def serve_requests(pipe: Connection) -> None:
    executor = ThreadPoolExecutor()
    requests: Queue[str | None] = Queue()
    busy, stdin_closed = Event(), Event()
    Thread(target=read_requests, args=(requests, busy, stdin_closed), daemon=True, name='ReadRequests').start()
    i = 0
    while (line := requests.get()) is not None:
        busy.set()
        if stdin_closed.is_set():
            break  # parent is gone, no one is waiting for the result
        i += 1
        with TemporaryDirectory(suffix=f'.pc{i}') as base_tdir, override_base_dir(base_tdir):
            try:
                path = bytes.fromhex(line.rstrip()).decode()
                result = count_pages(path, executor)
            except Exception as e:
                import traceback

                result = str(e), traceback.format_exc()
            try:
                eintr_retry_call(pipe.send, result)
            except EOFError, OSError:
                # Parent is gone. Exit immediately as the stdin reader
                # thread may be blocked, which can cause a fatal error during
                # interpreter shutdown.
                os._exit(0)
            # Clear busy before removing the temp dir so that a normal
            # shutdown by the parent does not interrupt the cleanup
            busy.clear()


def worker_main(pipe_fd: int) -> None:
    from calibre.utils.formatter import set_template_error_reporter

    set_template_error_reporter()
    with suppress(KeyboardInterrupt), Connection(pipe_fd, False, True) as pipe:
        serve_requests(pipe)


def test_line_counting(self: TestCase) -> None:
    line = 'a ' * CHARS_PER_LINE
    h1_line = 'h ' * head_map['h1'][0]

    def t(doc: str, expected: int) -> None:
        root = parse(doc)
        self.assertEqual(expected, get_line_count(root), doc)

    t(f'<p><!--{line}-->{line}<br>{line}', 2)
    t(f'<body>{line}<script>{line}</script>', 1)
    t(f'<body>{line}<span>{line}<p>', 2)
    t(f'<body>{line}<body>{line}', 2)
    t(f'<h1>{h1_line}<p>{line}', 4)
    t('<p>', 0), t('<h1>', 0)
    r = parse('<p><i>abc')
    self.assertEqual(count_char(r[1][0]), 3)
    r = parse('<p><img>')
    self.assertEqual(count_char(r[1][0]), 1000)


def test_txt_page_count(self: TestCase) -> None:
    with TemporaryDirectory() as tdir:
        path = os.path.join(tdir, 'test.txt')

        def t(text: str, *encodings: str) -> None:
            with open(path, 'wb') as f:
                f.write(text.encode('utf-8'))
            expected = count_pages_txt(path)
            self.assertEqual(expected, ceil(len(text) / CHARS_PER_PAGE))
            for enc in encodings:
                with open(path, 'wb') as f:
                    f.write(text.encode(enc))
                self.assertEqual(expected, count_pages_txt(path), enc)

        t('話說天下大勢，分久必合，合久必分。' * 400, 'big5', 'utf-16')
        t('话说天下大势，分久必合，合久必分。' * 400, 'gbk')
        t('吾輩は猫である。名前はまだ無い。' * 400, 'shift_jis', 'euc_jp')


def test_page_count(self: TestCase) -> None:
    from calibre.utils.resources import get_path as P

    files = (
        P('quick_start/eng.epub'),
        P('quick_start/swe.epub'),
        P('quick_start/fra.epub'),
        P('common-english-words.txt'),
    )
    with TemporaryDirectory() as tdir, Server(max_jobs_per_worker=2) as s:
        if not iswindows:
            test_hung_worker(self, s, tdir)
        # also checks that the server is usable after a hung worker was killed
        for x in files:
            res = s.count_pages(x)
            self.assertIsInstance(res, int, f'Counting pages for {x} failed with result: {res}')


def test_hung_worker(self: TestCase, s: Server, tdir: str) -> None:
    # Opening a FIFO for reading blocks until there is a writer, so the worker hangs
    fifo = os.path.join(tdir, 'hang.txt')
    os.mkfifo(fifo)

    def check(exc: type[Exception], timeout: float | None = None, abort: Callable[[], bool] | None = None) -> None:
        s.ensure_worker()
        w = s.worker
        assert w is not None
        with self.assertRaises(exc):
            s.count_pages(fifo, timeout=timeout, abort=abort)
        self.assertIsNone(s.worker)
        self.assertIsNotNone(w.returncode, 'hung worker was not killed')

    check(PageCountTimeout, timeout=0.01)
    check(PageCountAborted, abort=lambda: True)


def develop() -> None:
    import time

    paths = sys.argv[1:]
    executor = ThreadPoolExecutor()
    for x in paths:
        st = time.monotonic()
        res = count_pages(x, executor)
        print(x, f'{time.monotonic() - st:.2f}', res, flush=True)


if __name__ == '__main__':
    develop()
