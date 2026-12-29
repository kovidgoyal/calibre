#!/usr/bin/env python
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import errno
import json as jsonlib
import os
import tempfile
import time
from functools import partial
from hashlib import sha256
from threading import Lock, RLock
from typing import IO, TYPE_CHECKING, cast

from calibre.constants import cache_dir, iswindows
from calibre.customize.ui import plugin_for_input_format
from calibre.db.book_storage import validate_book_storage
from calibre.ebooks.metadata import authors_to_string
from calibre.srv.errors import BookNotFound, HTTPBadRequest, HTTPForbidden, HTTPNotFound
from calibre.srv.last_read import last_read_cache
from calibre.srv.metadata import book_as_json
from calibre.srv.render_book import RENDER_VERSION
from calibre.srv.routes import endpoint, json
from calibre.srv.utils import get_db, get_library_data, is_recipe_fmt
from calibre.utils.filenames import path_from_root, rmtree
from calibre.utils.localization import _
from calibre.utils.resources import get_path as P
from calibre.utils.serialize import json_dumps
from polyglot.builtins import as_unicode

if TYPE_CHECKING:
    from collections.abc import Callable

    from calibre.db.book_storage import BookStorageEntry
    from calibre.srv.handler import Context
    from calibre.srv.http_response import ETaggedDynamicOutput, ETaggedFile, RequestData
    from calibre.srv.jobs import Job

cache_lock = RLock()
queued_jobs: dict[str, int] = {}
failed_jobs: dict[str, tuple[bool | None, str | None]] = {}


def abspath(x: str) -> str:
    x = os.path.abspath(x)
    if iswindows and not x.startswith('\\\\?\\'):
        x = '\\\\?\\' + os.path.abspath(x)
    return x


_books_cache_dir: str | None = None


def books_cache_dir() -> str:
    global _books_cache_dir
    if _books_cache_dir:
        return _books_cache_dir
    base = abspath(os.path.join(cache_dir(), 'srvb'))
    for d in 'sf':
        try:
            os.makedirs(os.path.join(base, d))
        except OSError as e:
            if e.errno != errno.EEXIST:
                raise
    _books_cache_dir = base
    return base


def book_hash(library_uuid: str, book_id: int, fmt: str, size: int, mtime: int) -> str:
    raw = json_dumps((library_uuid, book_id, fmt.upper(), size, mtime, RENDER_VERSION))
    return as_unicode(sha256(raw).hexdigest())


staging_cleaned = False


def safe_remove(x: str, is_file: bool | None = None) -> None:
    if is_file is None:
        is_file = os.path.isfile(x)
    try:
        os.remove(x) if is_file else rmtree(x, ignore_errors=True)
    except OSError:
        pass


def queue_job(ctx: Context, copy_format_to: Callable[[IO[bytes]], object], bhash: str, fmt: str, book_id: int, size: int, mtime: int) -> int | None:
    global staging_cleaned
    tdir = os.path.join(books_cache_dir(), 's')
    if not staging_cleaned:
        staging_cleaned = True
        for x in os.listdir(tdir):
            safe_remove(os.path.join(tdir, x))
    fd, pathtoebook = tempfile.mkstemp(prefix='', suffix=('.' + fmt.lower()), dir=tdir)
    with os.fdopen(fd, 'wb') as f:
        copy_format_to(f)
    tdir = tempfile.mkdtemp('', '', tdir)
    job_id = ctx.start_job(
        f'Render book {book_id} ({fmt})',
        'calibre.srv.render_book',
        'render',
        args=(pathtoebook, tdir, {'size': size, 'mtime': mtime, 'hash': bhash}),
        job_done_callback=job_done,
        job_data=(bhash, pathtoebook, tdir),
    )
    if job_id is None:  # the server is shutting down
        safe_remove(pathtoebook)
        safe_remove(tdir, False)
    else:
        queued_jobs[bhash] = job_id
    return job_id


last_final_clean_time: float = 0
# Rendered books not accessed for this long are deleted from the cache
CLEAN_INTERVAL: float = 24 * 60 * 60
# Mark a book as in use at most once every this many seconds while its files
# are being downloaded, to avoid a filesystem write for every file
TOUCH_INTERVAL: float = CLEAN_INTERVAL / 24


def last_access_path(entry: str) -> str:
    # The mtime of the manifest is the last time the book was opened. Entries
    # left without one by a failed force reload or an incomplete delete use
    # their own mtime instead, as do stray files.
    mpath = os.path.join(entry, 'calibre-book-manifest.json')
    try:
        os.stat(mpath)
    except FileNotFoundError, NotADirectoryError:
        return entry
    return mpath


def mark_in_use(ctx: Context, base: str) -> None:
    # Called after a file from the rendered book at base has been opened, to
    # stop clean_final() from deleting the book while it is being read. The
    # viewer always fetches the manifest, which marks the book as in use,
    # before fetching files, so this only matters for downloads lasting longer
    # than TOUCH_INTERVAL and for other clients.
    try:
        path = last_access_path(base)
        if time.time() - os.path.getmtime(path) < TOUCH_INTERVAL:
            # Recently marked, far from expiry, no need to take the lock
            return
        # Serialize with clean_final() which runs under cache_lock so that a
        # book cannot be deleted between its expiry check and its removal
        # after having been marked here
        with cache_lock:
            os.utime(path, None)
    except FileNotFoundError:
        pass  # the book was deleted after the file was opened, nothing to keep
    except OSError as e:
        if ctx.log is not None:
            ctx.log.warn(f'Failed to mark rendered book {base!r} as in use, it may be removed from the cache while being read: {e}')


def clean_final(interval: float = CLEAN_INTERVAL) -> str | None:
    # Must be called with cache_lock held. Moves books that have not been
    # accessed for interval seconds into a trash directory and returns it, so
    # that the caller can delete it after releasing cache_lock, as there may
    # be very many of them.
    global last_final_clean_time
    now = time.time()
    if now - last_final_clean_time < interval:
        return None
    last_final_clean_time = now
    base = books_cache_dir()
    fdir = os.path.join(base, 'f')
    trash: str | None = None
    for x in os.listdir(fdir):
        path = os.path.join(fdir, x)
        try:
            tm = os.path.getmtime(last_access_path(path))
        except OSError:
            continue
        if now - tm >= interval:
            # This book has not been accessed for a long time, delete it
            if trash is None:
                # Any leftovers from a crash are removed by queue_job() at startup
                trash = tempfile.mkdtemp('', 'trash-', os.path.join(base, 's'))
            try:
                os.rename(path, os.path.join(trash, x))
            except OSError:
                # Can fail on Windows if a file in it is open
                safe_remove(path)
    return trash


def rename_with_retry(a: str, b: str, sleep_time: float = 1) -> None:
    try:
        os.rename(a, b)
    except PermissionError:
        if iswindows:
            time.sleep(sleep_time)  # In case something has temporarily locked a file
            os.rename(a, b)
        else:
            raise


def job_done(job: Job) -> None:
    trash: str | None = None
    with cache_lock:
        bhash, pathtoebook, tdir = cast('tuple[str, str, str]', job.data)
        queued_jobs.pop(bhash, None)
        safe_remove(pathtoebook)
        if job.failed:
            failed_jobs[bhash] = (job.was_aborted, job.traceback)
            safe_remove(tdir, False)
        else:
            try:
                dest = os.path.join(books_cache_dir(), 'f', bhash)
                safe_remove(dest, False)
                rename_with_retry(tdir, dest)
            except Exception:
                import traceback

                failed_jobs[bhash] = (False, traceback.format_exc())
            # Done after the book is in place so that a failure here does not
            # fail rendering, errors are logged by the job manager
            trash = clean_final()
    if trash is not None:
        safe_remove(trash, False)


def client_traceback(ctx: Context, rd: RequestData, tb: str | None) -> str | None:
    # Tracebacks contain paths on the server. The viewer only reports a failure
    # if this is not empty, so it cannot simply be removed.
    if tb and not ctx.has_write_access(rd):
        return _('Processing the book failed, see the server log for details')
    return tb


@endpoint('/book-manifest/{book_id}/{fmt}', postprocess=json, types={'book_id': int})
def book_manifest(ctx: Context, rd: RequestData, book_id: int, fmt: str) -> dict[str, object]:
    db, library_id = get_library_data(ctx, rd)[:2]
    force_reload = rd.query.get('force_reload') == '1'
    if is_recipe_fmt(fmt):
        raise HTTPForbidden('Viewing recipe files is not allowed, as they allow code execution')
    if plugin_for_input_format(fmt) is None:
        raise HTTPNotFound(f'The format {fmt.upper()} cannot be viewed')
    if not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    with db.safe_read_lock:
        fm = db.format_metadata(book_id, fmt, allow_cache=False)
        if not fm:
            raise HTTPNotFound(f'No {fmt} format for the book (id:{book_id}) in the library: {library_id}')
        size, mtime = map(int, (fm['size'], time.mktime(fm['mtime'].utctimetuple()) * 10))
        bhash = book_hash(db.library_id, book_id, fmt, size, mtime)
        with cache_lock:
            mpath = abspath(os.path.join(books_cache_dir(), 'f', bhash, 'calibre-book-manifest.json'))
            if force_reload:
                safe_remove(mpath, True)
            try:
                os.utime(mpath, None)
                with open(mpath, 'rb') as f:
                    ans = jsonlib.load(f)
                ans['metadata'] = book_as_json(db, book_id)
                user = rd.username or None
                ans['last_read_positions'] = db.get_last_read_positions(book_id, fmt, user) if user else []
                ans['annotations_map'] = db.annotations_map_for_book(book_id, fmt, user_type='web', user=user or '*')
                ans['book_storage'] = db.book_storage_for_book(book_id, fmt, user_type='web', user=user) if user else None
                return ans
            except OSError as e:
                if e.errno != errno.ENOENT:
                    raise
            x = failed_jobs.pop(bhash, None)
            if x is not None:
                return {'aborted': x[0], 'traceback': client_traceback(ctx, rd, x[1]), 'job_status': 'finished'}
            job_id = queued_jobs.get(bhash)
            if job_id is None:
                job_id = queue_job(ctx, partial(db.copy_format_to, book_id, fmt), bhash, fmt, book_id, size, mtime)
    # job_id is None when the server is shutting down
    status, result, tb, aborted = (None, None, None, None) if job_id is None else ctx.job_status(job_id)
    return {'aborted': aborted, 'traceback': client_traceback(ctx, rd, tb), 'job_status': status, 'job_id': job_id}


@endpoint('/book-file/{book_id}/{fmt}/{size}/{mtime}/{+name}', types={'book_id': int, 'size': int, 'mtime': int})
def book_file(ctx: Context, rd: RequestData, book_id: int, fmt: str, size: int, mtime: int, name: str) -> ETaggedFile:
    db, library_id = get_library_data(ctx, rd)[:2]
    if not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    bhash = book_hash(db.library_id, book_id, fmt, size, mtime)
    base = abspath(os.path.join(books_cache_dir(), 'f', bhash))
    try:
        mpath = path_from_root(base, name)
    except ValueError:
        raise HTTPNotFound(f'No book file with hash: {bhash} and name: {name}')
    try:
        ans = rd.filesystem_file_with_custom_etag(open(mpath, 'rb'), bhash, name)  # ruff: ignore[open-file-without-context-manager]
    except OSError as e:
        # Opening a directory fails with EACCES on Windows
        if e.errno in (errno.ENOENT, errno.EISDIR, errno.ENOTDIR) or os.path.isdir(mpath):
            raise HTTPNotFound(f'No book file with hash: {bhash} and name: {name}')
        raise
    mark_in_use(ctx, base)
    # The Content-Type is guessed from the file name, which is controlled by
    # the book, so a book could have a file served as HTML from the server's
    # origin. These files are only ever fetched by the viewer and converted to
    # blobs, never rendered directly, so sandbox them unconditionally. This
    # prevents scripts in a book from opening them in a window that is not
    # sandboxed and thereby gaining access to the server's origin.
    rd.outheaders['Content-Security-Policy'] = 'sandbox'
    rd.outheaders['X-Content-Type-Options'] = 'nosniff'
    return ans


@endpoint('/book-get-last-read-position/{library_id}/{+which}', postprocess=json)
def get_last_read_position(ctx: Context, rd: RequestData, library_id: str, which: str) -> dict[str, object]:
    """
    Get last read position data for the specified books, where which is of the form:
    book_id1-fmt1_book_id2-fmt2,...
    """
    db = get_db(ctx, rd, library_id)
    user = rd.username or None
    if not user:
        raise HTTPNotFound('login required for sync')
    ans = {}
    allowed_book_ids = ctx.allowed_book_ids(rd, db)
    for item in which.split('_'):
        book_id, fmt = item.partition('-')[::2]
        try:
            book_id = int(book_id)
        except Exception:
            continue
        if book_id not in allowed_book_ids:
            continue
        key = f'{book_id}:{fmt}'
        ans[key] = db.get_last_read_positions(book_id, fmt, user)
    return ans


@endpoint('/book-set-last-read-position/{library_id}/{book_id}/{+fmt}', types={'book_id': int}, methods=('POST',), needs_db_write=True)
def set_last_read_position(ctx: Context, rd: RequestData, library_id: str, book_id: int, fmt: str) -> bytes:
    db = get_db(ctx, rd, library_id)
    user = rd.username
    if not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    if not user:
        raise HTTPForbidden('Last read positions are only saved for logged in users')
    try:
        data = jsonlib.load(rd.request_body_file)
        device, cfi, pos_frac = data['device'], data['cfi'], data['pos_frac']
    except Exception:
        raise HTTPNotFound('Invalid data')
    cfi = cfi or None
    db.set_last_read_position(book_id, fmt, user=user, device=device, cfi=cfi, pos_frac=pos_frac)
    with db.safe_read_lock:
        tt = cast('str', db._field_for('title', book_id))  # books always have a title
        tt += ' ' + _('by') + ' ' + authors_to_string(db._field_for('authors', book_id))
    last_read_cache().add_last_read_position(library_id, book_id, fmt, user, cfi, pos_frac, tt)
    rd.outheaders['Content-type'] = 'text/plain'
    return b''


@endpoint('/book-get-annotations/{library_id}/{+which}', postprocess=json)
def get_annotations(ctx: Context, rd: RequestData, library_id: str, which: str) -> dict[str, object]:
    """
    Get annotations and last read position data for the specified books, where which is of the form:
    book_id1-fmt1_book_id2-fmt2,...
    """
    db = get_db(ctx, rd, library_id)
    user = rd.username or '*'
    ans = {}
    allowed_book_ids = ctx.allowed_book_ids(rd, db)
    for item in which.split('_'):
        book_id, fmt = item.partition('-')[::2]
        try:
            book_id = int(book_id)
        except Exception:
            continue
        if book_id not in allowed_book_ids:
            continue
        key = f'{book_id}:{fmt}'
        ans[key] = {
            'last_read_positions': db.get_last_read_positions(book_id, fmt, user),
            'annotations_map': db.annotations_map_for_book(book_id, fmt, user_type='web', user=user) if user else {},
        }
    return ans


@endpoint(
    '/book-update-annotations/{library_id}/{book_id}/{+fmt}',
    types={'book_id': int},
    methods=('POST',),
    needs_db_write=True,
)
def update_annotations(ctx: Context, rd: RequestData, library_id: str, book_id: int, fmt: str) -> bytes:
    db = get_db(ctx, rd, library_id)
    user = rd.username or '*'
    if not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    try:
        amap = jsonlib.load(rd.request_body_file)
    except Exception:
        raise HTTPNotFound('Invalid data')
    alist = []
    for val in amap.values():
        if val:
            alist.extend(val)
    db.merge_annotations_for_book(book_id, fmt, alist, user_type='web', user=user)
    return b''


@endpoint('/book-get-storage/{library_id}/{book_id}/{+fmt}', types={'book_id': int}, postprocess=json)
def get_book_storage(ctx: Context, rd: RequestData, library_id: str, book_id: int, fmt: str) -> BookStorageEntry | None:
    """
    Get the per book storage (localStorage for scripts in the book) for the
    current user. Returns null if there is no storage or the user is not logged
    in, as storage is not saved on the server for anonymous users.
    """
    db = get_db(ctx, rd, library_id)
    if not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    if not rd.username:
        return None
    return db.book_storage_for_book(book_id, fmt, user_type='web', user=rd.username)


@endpoint(
    '/book-set-storage/{library_id}/{book_id}/{+fmt}',
    types={'book_id': int},
    methods=('POST',),
    needs_db_write=True,
    postprocess=json,
)
def set_book_storage(ctx: Context, rd: RequestData, library_id: str, book_id: int, fmt: str) -> BookStorageEntry:
    """
    Set the per book storage for the current user, unless the storage on the
    server is newer. Returns the storage on the server after the update. The
    POST body must be a JSON object of the form: {"timestamp": seconds since
    epoch, "data": {key: value}}. Only available to logged in users.
    """
    db = get_db(ctx, rd, library_id)
    if not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    if not rd.username:
        raise HTTPForbidden('Book storage is only available to logged in users')
    try:
        entry = validate_book_storage(jsonlib.load(rd.request_body_file))
    except ValueError as err:
        raise HTTPBadRequest(f'Invalid book storage: {err}')
    return db.update_book_storage_for_book(book_id, fmt, entry, user_type='web', user=rd.username)


mathjax_lock = Lock()
mathjax_manifest: dict | None = None


def manifest_as_json() -> bytes:
    return P('mathjax/manifest.json', data=True, allow_user_override=False)


def get_mathjax_manifest() -> dict:
    global mathjax_manifest
    with mathjax_lock:
        if mathjax_manifest is None:
            mathjax_manifest = jsonlib.loads(manifest_as_json())
    return mathjax_manifest


@endpoint('/mathjax/{+which=""}', auth_required=False)
def mathjax(ctx: Context, rd: RequestData, which: str) -> ETaggedDynamicOutput | ETaggedFile:
    manifest = get_mathjax_manifest()
    if not which:
        return rd.etagged_dynamic_response(manifest['etag'], manifest_as_json, content_type='application/json; charset=UTF-8')
    if which not in manifest['files']:
        raise HTTPNotFound(f'No MathJax file named: {which}')
    path = os.path.abspath(P('mathjax/' + which, allow_user_override=False))
    if not path.startswith(P('mathjax', allow_user_override=False)):
        raise HTTPNotFound(f'No MathJax file named: {which}')
    return rd.filesystem_file_with_constant_etag(open(path, 'rb'), manifest['etag'])
