#!/usr/bin/env python
# License: GPL v3 Copyright: 2018, Kovid Goyal <kovid at kovidgoyal.net>

import atexit
import errno
import json
import os
import tempfile
import time
from hashlib import sha1
from itertools import count
from threading import Lock
from typing import TYPE_CHECKING, TypedDict

from calibre import walk
from calibre.constants import cache_dir, iswindows
from calibre.srv.render_book import RENDER_VERSION
from calibre.utils.filenames import atomic_rename, rmtree
from calibre.utils.ipc.simple_worker import start_pipe_worker
from calibre.utils.lock import ExclusiveFile
from calibre.utils.serialize import msgpack_dumps
from calibre.utils.short_uuid import uuid4
from polyglot.builtins import as_bytes, as_unicode

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator
    from unittest import TestSuite

    from calibre.utils.ipc.simple_worker import PipeWorker

    class CacheInstance(TypedDict):
        # An entry in the viewer book cache metadata
        path: str
        id: str
        status: str
        mtime: float
        atime: float
        key: str
        file_mtime: float
        file_size: int
        cache_size: int
        book_path: str


if iswindows:
    from calibre_extensions import winutil

DAY = 24 * 3600
VIEWER_VERSION = 1
td_counter = count()


def book_cache_dir() -> str:
    return getattr(book_cache_dir, 'override', os.path.join(cache_dir(), 'ev2'))


def cache_lock() -> ExclusiveFile:
    # A separate file is locked as the index itself is replaced when written
    return ExclusiveFile(os.path.join(book_cache_dir(), 'metadata.lock'), timeout=600)


def metadata_path() -> str:
    return os.path.join(book_cache_dir(), 'metadata.json')


def read_metadata() -> dict:
    "Read the cache index, must be called with cache_lock() held"
    try:
        with open(metadata_path(), 'rb') as f:
            return json.loads(f.read())
    except FileNotFoundError, ValueError:
        return {'entries': {}, 'last_clear_at': 0}


def book_hash(path: str, size: int, mtime: float) -> str:
    path = os.path.normcase(os.path.abspath(path))
    raw = json.dumps((path, size, mtime, RENDER_VERSION, VIEWER_VERSION))
    if not isinstance(raw, bytes):
        raw = raw.encode('utf-8')
    return as_unicode(sha1(raw).hexdigest())


def safe_makedirs(path: str) -> str:
    try:
        os.makedirs(path)
    except OSError as err:
        if err.errno != errno.EEXIST:
            raise
    return path


def robust_rmtree(x: str) -> bool:
    retries = 2 if iswindows else 1  # retry on windows to get around the idiotic mandatory file locking
    for i in range(retries):
        try:
            try:
                rmtree(x)
            except UnicodeDecodeError:
                rmtree(as_bytes(x))
            return True
        except OSError as e:
            if iswindows and e.winerror == winutil.ERROR_SHARING_VIOLATION:
                time.sleep(0.1)
    return False


def is_transient_windows_lock_error(e: OSError) -> bool:
    # Antivirus/file sync software holding a file open inside a directory
    # causes renaming the directory to fail with ERROR_ACCESS_DENIED rather
    # than ERROR_SHARING_VIOLATION
    return iswindows and getattr(e, 'winerror', None) in (winutil.ERROR_SHARING_VIOLATION, winutil.ERROR_LOCK_VIOLATION, winutil.ERROR_ACCESS_DENIED)


def robust_rename(a: str, b: str) -> OSError | None:
    "Rename a to b, returning None on success or the last error on failure"
    # retry on windows to get around the idiotic mandatory file locking, for
    # up to about 15 seconds as on-access antivirus scanning of large books can take a while
    delays = (0.1,) * 5 + (0.25,) * 4 + (0.5,) * 4 + (1,) * 11 if iswindows else ()
    for delay in delays:
        try:
            os.rename(a, b)
            return None
        except OSError as e:
            if not is_transient_windows_lock_error(e):
                return e
            time.sleep(delay)
    try:
        os.rename(a, b)
    except OSError as e:
        return e
    return None


def clear_temp(temp_path: str) -> None:
    now = time.time()
    for x in os.listdir(temp_path):
        x = os.path.join(temp_path, x)
        mtime = os.path.getmtime(x)
        if now - mtime > DAY:
            robust_rmtree(x)


def expire_cache(path: str, instances: list[CacheInstance], max_age: float) -> None:
    now = time.time()
    remove = [x for x in instances if now - x['atime'] > max_age and x['status'] == 'finished']
    for instance in remove:
        if robust_rmtree(os.path.join(path, instance['path'])):
            instances.remove(instance)


def expire_old_versions(path: str, instances: Iterable[CacheInstance]) -> Iterator[CacheInstance]:
    instances = filter(lambda x: x['status'] == 'finished', instances)
    remove = sorted(instances, key=lambda x: x['atime'], reverse=True)[1:]
    for instance in remove:
        if robust_rmtree(os.path.join(path, instance['path'])):
            yield instance


def expire_cache_and_temp(temp_path: str, finished_path: str, metadata: dict, max_age: float, force_expire: bool) -> None:
    now = time.time()
    if now - metadata['last_clear_at'] < DAY and max_age >= 0 and not force_expire:
        return
    clear_temp(temp_path)
    entries = metadata['entries']
    path_key_map = {}
    for key, instances in tuple(entries.items()):
        if instances:
            expire_cache(finished_path, instances, max_age)
            if not instances:
                del entries[key]
            else:
                for x in instances:
                    book_path = x.get('book_path')
                    if book_path:
                        path_key_map.setdefault(book_path, []).append(key)
    for keys in path_key_map.values():
        instances = []
        for key in keys:
            instances += entries.get(key, [])
        if len(instances) > 1:
            removed = tuple(expire_old_versions(finished_path, instances))
            if removed:
                for r in removed:
                    rkey = r['key']
                    if rkey in entries:
                        try:
                            entries[rkey].remove(r)
                        except ValueError:
                            pass
                        if not entries[rkey]:
                            del entries[rkey]
    metadata['last_clear_at'] = now


def prepare_convert(temp_path: str, key: str, st: os.stat_result, book_path: str) -> CacheInstance:
    tdir = tempfile.mkdtemp(dir=temp_path, prefix=f'c{next(td_counter)}-')
    now = time.time()
    return {
        'path': os.path.basename(tdir),
        'id': uuid4(),
        'status': 'working',
        'mtime': now,
        'atime': now,
        'key': key,
        'file_mtime': st.st_mtime,
        'file_size': st.st_size,
        'cache_size': 0,
        'book_path': book_path,
    }


class ConversionFailure(ValueError):
    def __init__(self, book_path: str, worker_output: str) -> None:
        self.book_path = book_path
        self.worker_output = worker_output
        ValueError.__init__(self, f'Failed to convert book: {book_path} with error:\n{worker_output}')


preloaded_worker: PipeWorker | None = None
running_workers: list[PipeWorker] = []
# Books can be loaded in multiple threads at once
preloaded_worker_lock = Lock()


def create_worker() -> PipeWorker:
    import subprocess

    return start_pipe_worker('from calibre.srv.render_book import viewer_main; viewer_main()', stderr=subprocess.STDOUT)


def clean_running_workers() -> None:
    global preloaded_worker
    if preloaded_worker is not None:
        preloaded_worker.kill()
        preloaded_worker.wait()
        preloaded_worker = None
    for p in running_workers:
        if p.poll() is None:
            p.kill()
            p.wait()
    del running_workers[:]


def initialize_worker() -> None:
    global preloaded_worker
    with preloaded_worker_lock:
        if preloaded_worker is None:
            preloaded_worker = create_worker()
            atexit.register(clean_running_workers)


def take_worker() -> PipeWorker:
    "Return the preloaded worker, creating a replacement for it"
    global preloaded_worker
    with preloaded_worker_lock:
        p = preloaded_worker or create_worker()
        preloaded_worker = create_worker()
    return p


def do_convert(path: str, temp_path: str, key: str, instance: CacheInstance) -> None:
    tdir = os.path.join(temp_path, instance['path'])
    p = take_worker()
    running_workers.append(p)
    data = msgpack_dumps((
        path,
        tdir,
        {'size': instance['file_size'], 'mtime': instance['file_mtime'], 'hash': key},
    ))
    try:
        stdout, _ = p.communicate(data)
        if p.returncode != 0:
            raise ConversionFailure(path, stdout.decode('utf-8', 'replace'))
    finally:
        try:
            running_workers.remove(p)
        except Exception:
            pass
    size = 0
    for f in walk(tdir):
        size += os.path.getsize(f)
    instance['cache_size'] = size


def save_metadata(metadata: dict) -> None:
    "Write the cache index, must be called with cache_lock() held"
    path = metadata_path()
    with open(path + '.tmp', 'wb') as f:
        f.write(as_bytes(json.dumps(metadata, indent=2)))
    atomic_rename(path + '.tmp', path)


def prepare_book(
    path: str,
    convert_func: Callable[[str, str, str, CacheInstance], None] = do_convert,
    max_age: float = 30 * DAY,
    force: bool = False,
    prepare_notify: Callable[[], None] | None = None,
    force_expire: bool = False,
) -> str:
    st = os.stat(path)
    key = book_hash(path, st.st_size, st.st_mtime)
    finished_path = safe_makedirs(os.path.join(book_cache_dir(), 'f'))
    temp_path = safe_makedirs(os.path.join(book_cache_dir(), 't'))

    with cache_lock():
        metadata = read_metadata()
        entries: dict = metadata['entries']
        instances = entries.setdefault(key, [])
        for instance in tuple(instances):
            if instance['status'] == 'finished':
                if force:
                    robust_rmtree(os.path.join(finished_path, instance['path']))
                    instances.remove(instance)
                else:
                    instance['atime'] = time.time()
                    save_metadata(metadata)
                    return os.path.join(finished_path, instance['path'])
        if prepare_notify:
            prepare_notify()
        instance = prepare_convert(temp_path, key, st, path)
        instances.append(instance)
        save_metadata(metadata)
    convert_func(path, temp_path, key, instance)
    src_path = os.path.join(temp_path, instance['path'])
    with cache_lock():
        ans = tempfile.mkdtemp(dir=finished_path, prefix=f'c{next(td_counter)}-')
        instance['path'] = os.path.basename(ans)
        metadata = read_metadata()
        entries2: dict = metadata['entries']
        instances = entries2.setdefault(key, [])
        os.rmdir(ans)
        if (err := robust_rename(src_path, ans)) is not None:
            raise Exception(
                f'Failed to rename: "{src_path}" to "{ans}" probably some software such as an antivirus or file sync program'
                f' running on your computer has locked the files. Error: {err}'
            ) from err

        instance['status'] = 'finished'
        for q in instances:
            if q['id'] == instance['id']:
                q.update(instance)
                break
        expire_cache_and_temp(temp_path, finished_path, metadata, max_age, force_expire)
        save_metadata(metadata)
    return ans


def update_book(path: str, old_stat: os.stat_result, name_data_map: dict[str, bytes] | None = None) -> None:
    old_key = book_hash(path, old_stat.st_size, old_stat.st_mtime)
    finished_path = safe_makedirs(os.path.join(book_cache_dir(), 'f'))

    with cache_lock():
        st = os.stat(path)
        new_key = book_hash(path, st.st_size, st.st_mtime)
        if old_key == new_key:
            return
        metadata4 = read_metadata()
        entries3: dict = metadata4['entries']
        instances = entries3.get(old_key)
        if not instances:
            return
        for instance in tuple(instances):
            if instance['status'] == 'finished':
                entries3.setdefault(new_key, []).append(instance)
                instances.remove(instance)
                if not instances:
                    del entries3[old_key]
                instance['file_mtime'] = st.st_mtime
                instance['file_size'] = st.st_size
                if name_data_map:
                    for name, data in name_data_map.items():
                        dest = os.path.join(finished_path, instance['path'], name)
                        with open(dest + '.tmp', 'wb') as f2:
                            f2.write(data)
                        atomic_rename(dest + '.tmp', dest)
                save_metadata(metadata4)
                return


def find_tests() -> TestSuite:
    import unittest
    from unittest.mock import patch

    class TestViewerCache(unittest.TestCase):
        ae = unittest.TestCase.assertEqual

        def setUp(self) -> None:
            self.tdir = tempfile.mkdtemp()
            setattr(book_cache_dir, 'override', os.path.join(self.tdir, 'ev2'))

        def tearDown(self) -> None:
            rmtree(self.tdir)
            delattr(book_cache_dir, 'override')

        def test_viewer_cache(self) -> None:

            def convert_mock(path: str, temp_path: str, key: str, instance: CacheInstance) -> None:
                self.ae(instance['status'], 'working')
                self.ae(instance['key'], key)
                with open(os.path.join(temp_path, instance['path'], 'sentinel'), 'wb') as f:
                    f.write(b'test')

            def set_data(x: str | bytes) -> None:
                if not isinstance(x, bytes):
                    x = x.encode('utf-8')
                with open(book_src, 'wb') as f:
                    f.write(x)

            book_src = os.path.join(self.tdir, 'book.epub')
            set_data('a')
            path = prepare_book(book_src, convert_func=convert_mock)

            def read(x: str, mode: str = 'r') -> str | bytes:
                with open(x, mode) as f:
                    return f.read()

            self.ae(read(os.path.join(path, 'sentinel'), 'rb'), b'test')

            # Test that opening the same book uses the cache
            second_path = prepare_book(book_src, convert_func=convert_mock)
            self.ae(path, second_path)

            # Test that changing the book updates the cache
            set_data('bc')
            third_path = prepare_book(book_src, convert_func=convert_mock)
            self.assertNotEqual(path, third_path)

            # Test force reload
            fourth_path = prepare_book(book_src, convert_func=convert_mock)
            self.ae(third_path, fourth_path)
            fourth_path = prepare_book(book_src, convert_func=convert_mock, force=True)
            self.assertNotEqual(third_path, fourth_path)

            # Test cache expiry
            set_data('bcd')
            prepare_book(book_src, convert_func=convert_mock, max_age=-1000)
            self.ae([], os.listdir(os.path.join(book_cache_dir(), 'f')))

            # Test modifying a book and opening it repeatedly leaves only
            # a single entry for it in the cache
            opath = prepare_book(book_src, convert_func=convert_mock, force_expire=True)
            finished_entries = os.listdir(os.path.join(book_cache_dir(), 'f'))
            self.ae(len(finished_entries), 1)
            set_data('bcde' * 4096)
            npath = prepare_book(book_src, convert_func=convert_mock, force_expire=True)
            new_finished_entries = os.listdir(os.path.join(book_cache_dir(), 'f'))
            self.ae(len(new_finished_entries), 1)
            self.assertNotEqual(opath, npath)
            set_data('bcdef')
            prepare_book(book_src, convert_func=convert_mock, max_age=-1000, force_expire=True)
            self.ae([], os.listdir(os.path.join(book_cache_dir(), 'f')))
            with cache_lock():
                metadata = read_metadata()
                self.assertEqual(metadata['entries'], {})

            # Test updating cached book
            book_src = os.path.join(self.tdir, 'book2.epub')
            set_data('bb')
            path = prepare_book(book_src, convert_func=convert_mock)
            self.ae(read(os.path.join(path, 'sentinel'), 'rb'), b'test')
            bs = os.stat(book_src)
            set_data('cde')
            update_book(book_src, bs, name_data_map={'sentinel': b'updated'})
            self.ae(read(os.path.join(path, 'sentinel'), 'rb'), b'updated')
            self.ae(1, len(os.listdir(os.path.join(book_cache_dir(), 'f'))))
            with cache_lock():
                metadata = read_metadata()
            self.ae(len(metadata['entries']), 1)
            entry = list(metadata['entries'].values())[0]
            self.ae(len(entry), 1)
            entry = entry[0]
            st = os.stat(book_src)
            self.ae(entry['file_size'], st.st_size)
            self.ae(entry['file_mtime'], st.st_mtime)

        def test_interrupted_cache_index_write(self) -> None:
            os.makedirs(book_cache_dir())
            old = {'entries': {'a': []}, 'last_clear_at': 0}
            with cache_lock():
                save_metadata(old)
                with patch(f'{__name__}.atomic_rename', side_effect=OSError), self.assertRaises(OSError):
                    save_metadata({'entries': {}, 'last_clear_at': 1})
                self.ae(read_metadata(), old)

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestViewerCache)
