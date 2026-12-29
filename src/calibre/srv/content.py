#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import base64
import errno
import math
import os
import re
from contextlib import suppress
from functools import partial
from io import BytesIO
from json import load as load_json_file
from threading import Lock
from typing import IO, TYPE_CHECKING, cast
from urllib.parse import quote

from calibre import fit_image, guess_type, sanitize_file_name
from calibre.constants import __version__, config_dir, iswindows
from calibre.customize.ui import apply_null_metadata
from calibre.db.constants import DATA_DIR_NAME, DATA_FILE_PATTERN, RESOURCE_URL_SCHEME
from calibre.db.errors import NoSuchFormat
from calibre.ebooks.covers import cprefs, generate_cover, override_prefs, scale_cover, set_use_roman
from calibre.ebooks.metadata import authors_to_string
from calibre.ebooks.metadata.meta import set_metadata
from calibre.ebooks.metadata.opf2 import metadata_to_opf
from calibre.library.save_to_disk import find_plugboard
from calibre.srv.errors import BookNotFound, HTTPBadRequest, HTTPForbidden, HTTPNotFound
from calibre.srv.kosync import partial_md5, register_download
from calibre.srv.metadata import encode_stat_result
from calibre.srv.routes import endpoint, json
from calibre.srv.utils import get_db, get_use_roman, header_as_str, http_date
from calibre.utils.config_base import tweaks
from calibre.utils.date import timestampfromdt
from calibre.utils.filenames import ascii_filename, atomic_rename, make_long_path_useable, path_from_root
from calibre.utils.img import image_from_data, scale_image
from calibre.utils.localization import _
from calibre.utils.resources import get_image_path as I
from calibre.utils.resources import get_path as P
from calibre.utils.shared_file import share_open
from calibre.utils.speedups import ReadOnlyFileBuffer
from calibre.utils.themed_icons import themed_icon_paths
from polyglot.binary import as_hex_unicode, from_base64_bytes

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from calibre.db.cache import Cache
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.library.save_to_disk import Plugboards
    from calibre.srv.handler import Context
    from calibre.srv.http_response import ETaggedFile, RequestData

plugboard_content_server_value = 'content_server'
plugboard_content_server_formats = ['epub', 'mobi', 'azw3', 'pdf']
update_metadata_in_fmts = frozenset(plugboard_content_server_formats)
# Cached files are created under a lock for their path, so that each is
# created only once, while unrelated files are created concurrently. A fixed
# set of locks is used rather than one per path, a collision merely makes
# unrelated files wait.
path_locks = tuple(Lock() for i in range(64))
# Generating covers and setting metadata in files use global state that is not
# thread safe
generate_cover_lock = Lock()
set_metadata_lock = Lock()
rename_counter_lock = Lock()
# Versioned URLs change when the cover does, see cover_version() in library_data.pyj
IMMUTABLE_CACHE_CONTROL = 'private, max-age=31536000, immutable'


def lock_for_path(path: str) -> Lock:
    return path_locks[hash(path) % len(path_locks)]


# Get book formats/cover as a cached filesystem file {{{

rename_counter = 0


def reset_caches() -> None:
    pass


def open_for_write(fname: str) -> IO[bytes]:
    try:
        return share_open(fname, 'w+b')
    except OSError:
        try:
            os.makedirs(os.path.dirname(fname))
        except OSError:
            pass
    return share_open(fname, 'w+b')


def create_file_copy(
    ctx: Context,
    rd: RequestData,
    prefix: str,
    library_id: str,
    book_id: int,
    ext: str,
    mtime: datetime | float,
    copy_func: Callable[[IO[bytes]], object],
    extra_etag_data: str = '',
) -> ETaggedFile:
    """We cannot copy files directly from the library folder to the output
    socket, as this can potentially lock the library for an extended period. So
    instead we copy out the data from the library folder into a temp folder. We
    make sure to only do this copy once, using the previous copy, if there have
    been no changes to the data for the file since the last copy."""
    global rename_counter

    # Avoid too many items in a single directory for performance
    base = os.path.join(rd.tdir, 'fcache', ((f'{book_id:x}')[-3:]))
    if iswindows:
        base = '\\\\?\\' + os.path.abspath(base)  # Ensure fname is not too long for windows' API

    bname = f'{prefix}-{library_id}-{book_id:x}.{ext}'
    if '\\' in bname or '/' in bname:
        raise ValueError('File components must not contain path separators')
    fname = os.path.join(base, bname)
    used_cache = 'no'

    def safe_mtime() -> float | None:
        with suppress(OSError):
            return os.path.getmtime(fname)

    mt = mtime if isinstance(mtime, (int, float)) else timestampfromdt(mtime)
    with lock_for_path(fname):
        previous_mtime = safe_mtime()
        if previous_mtime is None or previous_mtime < mt:
            if previous_mtime is not None:
                # File exists and may be open, so we cannot change its
                # contents, as that would lead to corrupted downloads in any
                # clients that are currently downloading the file.
                if iswindows:
                    # On windows in order to re-use bname, we have to rename it
                    # before deleting it
                    with rename_counter_lock:
                        rename_counter += 1
                        dname = os.path.join(base, f'_{rename_counter:x}')
                    atomic_rename(fname, dname)
                    os.remove(dname)
                else:
                    os.remove(fname)
            ans = open_for_write(fname)
            copy_func(ans)
            ans.seek(0)
        else:
            try:
                ans = share_open(fname, 'rb')
                used_cache = 'yes'
            except OSError as err:
                if err.errno != errno.ENOENT:
                    raise
                ans = open_for_write(fname)
                copy_func(ans)
                ans.seek(0)
        if ctx.testing:
            rd.outheaders['Used-Cache'] = used_cache
            rd.outheaders['Tempfile'] = as_hex_unicode(fname)
        return rd.filesystem_file_with_custom_etag(ans, prefix, library_id, book_id, mt, extra_etag_data)


def write_generated_cover(db: Cache, book_id: int, width: int | None, height: int | None, destf: IO[bytes]) -> None:
    mi = db.get_metadata(book_id)
    with generate_cover_lock:
        set_use_roman(get_use_roman())
        if height is None:
            prefs = cprefs
        else:
            ratio = height / float(cprefs['cover_height'])
            prefs = override_prefs(cprefs)
            scale_cover(prefs, ratio)
        cdata = generate_cover(mi, prefs=prefs)
    destf.write(cdata)


def generated_cover(
    ctx: Context, rd: RequestData, library_id: str, db: Cache, book_id: int, width: int | None = None, height: int | None = None
) -> ETaggedFile:
    prefix = 'generated-cover'
    if height is not None:
        prefix += f'-{width}x{height}'

    mtime = timestampfromdt(db.field_for('last_modified', book_id))  # ty: ignore[invalid-argument-type]
    return create_file_copy(ctx, rd, prefix, library_id, book_id, 'jpg', mtime, partial(write_generated_cover, db, book_id, width, height))


def fill_box(width: int, height: int, bwidth: int, bheight: int) -> tuple[int, int]:
    """Return the size of the smallest box with the aspect ratio of the
    image that completely covers a box of size bwidth x bheight. Images that
    already fit inside such a box are left at their original size."""
    if width < 1 or height < 1:
        return width, height
    s = max(bwidth / width, bheight / height)
    if s >= 1:
        return width, height
    return math.ceil(width * s), math.ceil(height * s)


def cover(
    ctx: Context, rd: RequestData, library_id: str, db: Cache, book_id: int, width: int | None = None, height: int | None = None, fill: bool = False
) -> ETaggedFile:
    mtime = db.cover_last_modified(book_id)
    if mtime is None:
        return generated_cover(ctx, rd, library_id, db, book_id, width, height)
    if rd.query.get('v'):
        # Generated covers are not immutable as they depend on preferences
        rd.outheaders['Cache-Control'] = IMMUTABLE_CACHE_CONTROL
    prefix = 'cover'
    if width is None or height is None:  # callers specify either both or neither
        return create_file_copy(ctx, rd, prefix, library_id, book_id, 'jpg', mtime, partial(db.copy_cover_to, book_id))

    prefix += f'-{width}x{height}'
    if fill:
        prefix += '-fill'
    quality = min(99, max(50, tweaks['content_server_thumbnail_compression_quality']))

    def thumbnail() -> bytes:
        buf = BytesIO()
        db.copy_cover_to(book_id, buf)
        img, w, h = buf.getvalue(), width, height
        if fill:
            # Scale so the image covers the box rather than fits inside
            # it, for clients that display it with object-fit: cover
            img = image_from_data(img)
            w, h = fill_box(img.width(), img.height(), width, height)
        return scale_image(img, width=w, height=h, compression_quality=quality)[-1]

    disk_cache = ctx.thumbnail_cache
    if disk_cache is None or not disk_cache.usable:
        return create_file_copy(ctx, rd, prefix, library_id, book_id, 'jpg', mtime, lambda dest: dest.write(thumbnail()))
    mt = timestampfromdt(mtime)
    # Everything the thumbnail depends on. The calibre version as the scaling
    # code can change. The last modified time of the book changes with the
    # cover, unlike the mtime of the cover file on filesystems with a coarse
    # mtime resolution.
    last_modified = timestampfromdt(cast('datetime', db.field_for('last_modified', book_id)))
    path = disk_cache.path_for((__version__, db.library_id, book_id, mt, last_modified, width, height, fill, quality))
    data = b''
    used_cache = 'yes'
    with lock_for_path(path):
        ans = disk_cache.get(path)
        if ans is None:
            used_cache = 'no'
            data = thumbnail()
            ans = disk_cache.put(path, data)
    if ans is None:
        # Fall back to the cache in the temporary folder of this server
        return create_file_copy(ctx, rd, prefix, library_id, book_id, 'jpg', mtime, lambda dest: dest.write(data))
    if ctx.testing:
        rd.outheaders['Used-Cache'] = used_cache
        rd.outheaders['Tempfile'] = as_hex_unicode(path)
    return rd.filesystem_file_with_custom_etag(ans, prefix, library_id, book_id, mt, '')


def fname_for_content_disposition(fname: str, as_encoded_unicode: bool = False) -> str:
    if as_encoded_unicode:
        # See https://tools.ietf.org/html/rfc6266
        fname = sanitize_file_name(fname).encode('utf-8')  # ty: ignore[invalid-assignment]
        fname = str(quote(fname))
    else:
        fname = ascii_filename(fname).replace('"', '_')
    return fname


# Mimetypes that can run scripts in the browser, either directly or via an
# embedded stylesheet, when rendered as a document rather than downloaded.
SCRIPTABLE_MIMETYPES = frozenset({
    'text/html',
    'text/xml',
    'application/xhtml+xml',
    'application/xml',
    'image/svg+xml',
})


def needs_sandboxing(content_type: str) -> bool:
    mt = content_type.partition(';')[0].strip().lower()
    if mt in SCRIPTABLE_MIMETYPES:
        return True
    # PDFs, images and plain text are rendered inertly by browsers. Anything
    # unrecognized is sandboxed since the browser may sniff it as HTML.
    return not (mt == 'application/pdf' or mt.startswith(('image/', 'text/')))


def add_sandbox_headers(rd: RequestData, content_type: str) -> None:
    """
    Prevent user supplied content that is rendered inline by the browser from
    being able to script the server's origin. The sandbox directive applies to
    top level documents as well, so it protects both direct navigation to the
    URL and embedding of it in a frame.
    """
    if needs_sandboxing(content_type):
        rd.outheaders['X-Content-Type-Options'] = 'nosniff'
        rd.outheaders['Content-Security-Policy'] = 'sandbox allow-scripts allow-downloads'


def add_kobo_extension(rd: RequestData, fname: str, fmt: str) -> str:
    """
    The browser on Kobo devices only downloads KEPUB files if they are named .kepub.epub
    """
    if fmt.lower() == 'kepub':
        ua = header_as_str(rd.inheaders.get('User-Agent', ''))
        if 'Kobo Touch' in ua or '(eReader/' in ua:
            fname = fname.replace('!', '_') + '.epub'
    return fname


def book_filename(rd: RequestData, book_id: int, mi: Metadata, fmt: str | None, as_encoded_unicode: bool = False) -> str:
    au = authors_to_string(mi.authors or [_('Unknown')])
    title = mi.title or _('Unknown')
    ext = (fmt or '').lower()
    fname = f'{title[:30]} - {au[:30]}_{book_id}.{ext}'
    fname = fname_for_content_disposition(fname, as_encoded_unicode)
    return add_kobo_extension(rd, fname, ext)


def book_fmt(ctx: Context, rd: RequestData, library_id: str, db: Cache, book_id: int, fmt: str) -> ETaggedFile:
    mdata = db.format_metadata(book_id, fmt)
    if not mdata:
        raise NoSuchFormat()
    mtime = mdata['mtime']
    update_metadata = fmt in update_metadata_in_fmts
    extra_etag_data = ''

    if update_metadata:
        mi = db.get_metadata(book_id)
        assert mi.last_modified is not None  # Cache.get_metadata() always sets it
        mtime = max(mtime, mi.last_modified)
        # Get any plugboards for the Content server
        plugboards = cast('Plugboards | None', db.pref('plugboards'))
        if plugboards:
            cpb = find_plugboard(plugboard_content_server_value, fmt, plugboards)
            if cpb:
                # Transform the metadata via the plugboard
                newmi = mi.deepcopy_metadata()
                newmi.template_to_attribute(mi, cpb)
                mi = newmi
                extra_etag_data = repr(cpb)
    else:
        mi = db.get_proxy_metadata(book_id)

    # Servers not used for KOReader syncing do not record checksums
    kosync = ctx.user_manager.kosync_in_use
    source_document: str | None = None

    def copy_func(dest: IO[bytes]) -> None:
        nonlocal source_document
        db.copy_format_to(book_id, fmt, dest)
        if update_metadata:
            if kosync:
                # KOReader may also be given the unmodified library file by other means
                source_document = partial_md5(dest)
            if not mi.cover_data[-1]:
                cdata = db.cover(book_id)
                if cdata:
                    mi.cover_data = ('jpeg', cdata)
            with set_metadata_lock, apply_null_metadata:
                set_metadata(dest, mi, fmt)
            dest.seek(0)

    cd = sanitize_content_disposition(rd.query.get('content_disposition', 'attachment'))
    # Content-Type for this response is guessed from the filename when the
    # response is sent, see http_response.py
    add_sandbox_headers(rd, guess_type('x.' + fmt)[0] or '')
    rd.outheaders['Content-Disposition'] = (
        f'''{cd}; filename="{book_filename(rd, book_id, mi, fmt)}"; filename*=utf-8''{book_filename(rd, book_id, mi, fmt, as_encoded_unicode=True)}'''
    )

    ans = create_file_copy(ctx, rd, 'fmt', library_id, book_id, fmt, mtime, copy_func, extra_etag_data=extra_etag_data)
    if kosync:
        register_download(ctx, db, book_id, fmt, ans.output, source_document)
    return ans


# }}}


@endpoint('/static/{+what}', auth_required=False, cache_control=24)
def static(ctx: Context, rd: RequestData, what: str) -> IO[bytes]:
    if not what:
        raise HTTPNotFound()
    base = P('content-server', allow_user_override=False)
    try:
        path = path_from_root(base, what, reject_colon=True)
    except ValueError:
        raise HTTPNotFound('Naughty, naughty!')
    try:
        return share_open(path, 'rb')
    except OSError:
        raise HTTPNotFound()


@endpoint('/favicon.png', auth_required=False, cache_control=24)
def favicon(ctx: Context, rd: RequestData) -> IO[bytes]:
    return share_open(I('favicon-512.png'), 'rb')


@endpoint('/favicon.svg', auth_required=False, cache_control=24)
def favicon_svg(ctx: Context, rd: RequestData) -> IO[bytes]:
    return share_open(I('calibre.svg'), 'rb')


@endpoint('/favicon-192.png', auth_required=False, cache_control=24)
def favicon_192(ctx: Context, rd: RequestData) -> IO[bytes]:
    return share_open(I('favicon-192.png'), 'rb')


@endpoint('/apple-touch-icon.png', auth_required=False, cache_control=24)
def apple_touch_icon(ctx: Context, rd: RequestData) -> IO[bytes]:
    return share_open(I('apple-touch-icon.png'), 'rb')


@endpoint('/icon/{+which}', auth_required=False, cache_control=24)
def icon(ctx: Context, rd: RequestData, which: str) -> IO[bytes]:
    sz: str | int | None = rd.query.get('sz')
    if sz != 'full':
        try:
            sz = int(rd.query.get('sz', 48))
        except Exception:
            sz = 48
    if which in {'', '_'}:
        raise HTTPNotFound()
    cache_name = which
    if which.startswith('_'):
        base = os.path.join(config_dir, 'tb_icons')
        try:
            path = path_from_root(base, which[1:], reject_colon=True)
        except ValueError:
            raise HTTPNotFound('Naughty, naughty!')
        theme = rd.query.get('theme')
        if theme in ('dark', 'light'):
            # User icons can have variants for light and dark themes, see
            # calibre.utils.themed_icons. Use the one for the requested theme.
            if themed := themed_icon_paths(path).for_theme(theme == 'dark'):
                path = themed
        # User icons can be replaced, or gain theme variants, at any time, so
        # have browsers revalidate them (the ETag makes that cheap) and key
        # the scaled icon cache on the file actually used and its mtime.
        rd.outheaders['Cache-Control'] = 'no-cache, must-revalidate'
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            raise HTTPNotFound()
        cache_name = '_' + os.path.relpath(path, base).replace(os.sep, '/') + f'-{mtime}'
    else:
        base = P('images', allow_user_override=False)
        try:
            path = path_from_root(base, which, reject_colon=True)
        except ValueError:
            raise HTTPNotFound('Naughty, naughty!')
    if sz == 'full':
        try:
            return share_open(path, 'rb')
        except OSError:
            raise HTTPNotFound()
    cached = os.path.join(rd.tdir, 'icons', f'{sz}-{cache_name}.png')
    with lock_for_path(cached):
        try:
            return share_open(cached, 'rb')
        except OSError:
            pass
        try:
            src = share_open(path, 'rb')
        except OSError:
            raise HTTPNotFound()
        with src:
            idata = src.read()
            img = image_from_data(idata)
        scaled, width, height = fit_image(img.width(), img.height(), sz, sz)
        if scaled:
            idata = scale_image(img, width, height, as_png=True)[-1]
        ans = open_for_write(cached)
        ans.write(idata)
        ans.seek(0)
        return ans


@endpoint('/reader-background/{encoded_fname}', android_workaround=True)
def reader_background(ctx: Context, rd: RequestData, encoded_fname: str) -> IO[bytes]:
    base = os.path.abspath(os.path.normpath(os.path.join(config_dir, 'viewer', 'background-images')))
    try:
        q = path_from_root(base, bytes.fromhex(encoded_fname).decode('utf-8'), reject_colon=iswindows)
    except ValueError, UnicodeDecodeError:
        raise HTTPNotFound(f'Reader background {encoded_fname} not found')
    try:
        return share_open(make_long_path_useable(q), 'rb')
    except FileNotFoundError:
        raise HTTPNotFound(f'Reader background {encoded_fname} not found')


@endpoint('/reader-profiles/get-all', postprocess=json)
def get_all_reader_profiles(ctx: Context, rd: RequestData) -> dict:
    from calibre.gui2.viewer.config import load_viewer_profiles

    which = 'user:'
    if rd.username:
        which += rd.username
    return load_viewer_profiles(which)


@endpoint('/reader-profiles/save', methods={'POST'}, postprocess=json)
def save_reader_profile(ctx: Context, rd: RequestData) -> bool:
    try:
        data = load_json_file(rd.request_body_file)
        name, profile = data['name'], data['profile']
        if not isinstance(profile, dict) and profile is not None:
            raise TypeError(f'profile must be a dict not {type(profile)}')
    except Exception as err:
        raise HTTPBadRequest(f'Invalid query: {err}')
    from calibre.gui2.viewer.config import save_viewer_profile

    which = 'user:'
    if rd.username:
        which += rd.username
    save_viewer_profile(name, profile, which)
    return True


@endpoint('/get/{what}/{book_id}/{library_id=None}', android_workaround=True)
def get(ctx: Context, rd: RequestData, what: str, book_id: str | int, library_id: str | None) -> ETaggedFile | bytes | str:
    # book_id arrives from the route as a str
    book_id, rest = cast('str', book_id).partition('_')[::2]
    try:
        book_id = int(book_id)
    except Exception:
        raise HTTPNotFound(f'Book with id {book_id!r} does not exist')
    db = get_db(ctx, rd, library_id)
    if db is None:
        raise HTTPNotFound(f'Library {library_id!r} not found')
    with db.safe_read_lock:
        if not ctx.has_id(rd, db, book_id):
            raise BookNotFound(book_id, db)
        library_id = db.server_library_id  # in case library_id was None
        if what == 'thumb':
            sz = rd.query.get('sz')
            w, h = 60, 80
            if sz is None:
                if rest:
                    try:
                        w, h = map(int, rest.split('_'))
                    except Exception:
                        pass
            elif sz == 'full':
                w = h = None
            elif 'x' in sz:
                try:
                    w, h = map(int, sz.partition('x')[::2])
                except Exception:
                    pass
            else:
                try:
                    w = h = int(sz)
                except Exception:
                    pass
            fill = rd.query.get('fill') == '1' and w is not None and h is not None
            return cover(ctx, rd, library_id, db, book_id, width=w, height=h, fill=fill)
        elif what == 'cover':
            return cover(ctx, rd, library_id, db, book_id)
        elif what == 'opf':
            mi = db.get_metadata(book_id, get_cover=False)
            rd.outheaders['Content-Type'] = 'application/oebps-package+xml; charset=UTF-8'
            assert mi.last_modified is not None  # Cache.get_metadata() always sets it
            rd.outheaders['Last-Modified'] = http_date(timestampfromdt(mi.last_modified))
            return metadata_to_opf(mi)
        elif what == 'json':
            from calibre.srv.ajax import book_to_json

            data, last_modified = book_to_json(ctx, rd, db, book_id)
            rd.outheaders['Last-Modified'] = http_date(timestampfromdt(last_modified))
            # json() returns the JSON encoded bytes
            return cast('bytes', json(ctx, rd, get, data))
        else:
            try:
                return book_fmt(ctx, rd, library_id, db, book_id, what.lower())
            except NoSuchFormat:
                raise HTTPNotFound(f'No {what.lower()} format for the book {book_id!r}')


def resource_hash_to_url(ctx: Context, scheme: str, digest: str, library_id: str | None) -> str:
    kw: dict[str, str] = {'scheme': scheme, 'digest': digest}
    if library_id:
        kw['library_id'] = library_id
    return ctx.url_for('/get-note-resource', **kw)


def ensure_field_supports_notes(db: Cache, field: str) -> None:
    if not db.field_supports_notes(field):
        raise HTTPNotFound(f'The field {field!r} does not support notes')


def _get_note(ctx: Context, rd: RequestData, db: Cache, field: str, item_id: int, library_id: str | None) -> str:
    ensure_field_supports_notes(db, field)
    if not ctx.item_is_visible(rd, db, field, item_id):
        # Use the same error as for a non-existent item so as not to leak the existence of hidden items
        raise HTTPNotFound(f'Item {field!r}:{item_id!r} not found')
    note_data = db.notes_data_for(field, item_id)
    if not note_data:
        try:
            db.get_item_name(field, item_id)
        except KeyError:
            raise HTTPNotFound(f'Item {field!r}:{item_id!r} not found')
        return ''
    note_data.pop('searchable_text', None)  # ty: ignore[invalid-argument-type]
    resources = note_data.pop('resource_hashes', None)  # ty: ignore[invalid-argument-type]
    if resources:
        import re

        html = note_data['doc']

        def r(x: str) -> str:
            scheme, digest = x.split(':', 1)
            return f'{scheme}/{digest}'

        pat = re.compile(rf'{RESOURCE_URL_SCHEME}://({{}})'.format('|'.join(map(r, resources))))

        def sub(m: re.Match[str]) -> str:
            s, d = m.group(1).split('/', 1)
            return resource_hash_to_url(ctx, s, d, library_id)

        note_data['doc'] = pat.sub(sub, html)
    rd.outheaders['Last-Modified'] = http_date(note_data['mtime'])
    return note_data['doc']


@endpoint('/get-note/{field}/{item_id}/{library_id=None}', types={'item_id': int})
def get_note(ctx: Context, rd: RequestData, field: str, item_id: int, library_id: str | None) -> str:
    """
    Get the note as text/html for the specified field and item id.
    """
    db = get_db(ctx, rd, library_id)
    if db is None:
        raise HTTPNotFound(f'Library {library_id} not found')
    html = _get_note(ctx, rd, db, field, item_id, library_id)
    # Keep this mimetype text/plain to avoid XSS in case someone convinces a
    # user to use this endpoint directly
    rd.outheaders['Content-Type'] = 'text/plain; charset=UTF-8'
    return html


@endpoint('/get-note-from-item-val/{field}/{item}/{library_id=None}', postprocess=json)
def get_note_from_val(ctx: Context, rd: RequestData, field: str, item: str, library_id: str | None) -> dict[str, object]:
    db = get_db(ctx, rd, library_id)
    if db is None:
        raise HTTPNotFound(f'Library {library_id} not found')
    ensure_field_supports_notes(db, field)
    item_id = db.get_item_id(field, item)
    if not item_id:
        raise HTTPNotFound(f'Item {field!r}:{item!r} not found')
    html = _get_note(ctx, rd, db, field, item_id, library_id)
    return {'item_id': item_id, 'html': html}


@endpoint('/get-note-resource/{scheme}/{digest}/{library_id=None}')
def get_note_resource(ctx: Context, rd: RequestData, scheme: str, digest: str, library_id: str | None) -> bytes:
    """
    Get the data for a resource in a field note, such as an image.
    """
    db = get_db(ctx, rd, library_id)
    if db is None:
        raise HTTPNotFound(f'Library {library_id} not found')
    resource_hash = f'{scheme}:{digest}'
    if not ctx.notes_resource_is_visible(rd, db, resource_hash):
        raise HTTPNotFound(f'Notes resource {scheme}:{digest} not found')
    d = db.get_notes_resource(resource_hash)
    if not d:
        raise HTTPNotFound(f'Notes resource {scheme}:{digest} not found')
    name = d['name']
    content_type = guess_type(name)[0] or 'application/octet-stream'
    rd.outheaders['Content-Type'] = content_type
    add_sandbox_headers(rd, content_type)
    rd.outheaders['Content-Disposition'] = (
        f'''inline; filename="{fname_for_content_disposition(name)}"; filename*=utf-8''{fname_for_content_disposition(name, as_encoded_unicode=True)}'''
    )
    rd.outheaders['Last-Modified'] = http_date(d['mtime'])
    return d['data']


@endpoint('/set-note/{field}/{item_id}/{library_id=None}', needs_db_write=True, methods={'POST'}, types={'item_id': int})
def set_note(ctx: Context, rd: RequestData, field: str, item_id: int, library_id: str | None) -> str:
    """
    Set the note for a field  as HTML + text + resources.
    """
    db = get_db(ctx, rd, library_id)
    if db is None:
        raise HTTPNotFound(f'Library {library_id} not found')
    if ctx.restriction_for(rd, db):
        raise HTTPForbidden('Cannot use the set note interface with a user who has per library restrictions')
    ensure_field_supports_notes(db, field)
    try:
        db.get_item_name(field, item_id)
    except KeyError:
        raise HTTPNotFound(f'Item {field!r}:{item_id!r} not found')
    try:
        data = load_json_file(rd.request_body_file)
        if not isinstance(data, dict):
            raise TypeError('note data must be a dict')
        html, searchable_text, images = data['html'], data['searchable_text'], data['images']
    except Exception as err:
        raise HTTPBadRequest(f'Invalid query: {err}')
    srv_replacements: dict[str, str] = {}
    db_replacements: dict[str, str] = {}
    resources: list[str] = []
    res_pat = re.compile(r'get-note-resource/([a-zA-Z0-9]+)/([a-zA-Z0-9]+)')
    for key, img in images.items():
        try:
            is_new_image = img['data'].startswith('data:')
            if is_new_image:
                d = img['data'].encode('ascii')
                idx = d.index(b',')
                d = memoryview(d)[idx:]
                img_data = base64.standard_b64decode(d)
                fname = img['filename']
            else:
                m = res_pat.search(img['data'])
                assert m is not None
                scheme, digest = m.group(1), m.group(2)
                resources.append(f'{scheme}:{digest}')
        except Exception as err:
            raise HTTPBadRequest(f'Invalid query: {err}')
        if is_new_image:
            chash = db.add_notes_resource(img_data, fname)
            scheme, digest = chash.split(':', 1)
            resources.append(chash)
        srv_replacements[key] = resource_hash_to_url(ctx, scheme, digest, library_id)
        db_replacements[key] = f'{RESOURCE_URL_SCHEME}://{scheme}/{digest}'
    db_html = srv_html = html
    if db_replacements:
        db_html = re.sub(r'|'.join(map(re.escape, db_replacements)), lambda m: db_replacements[m.group()], html)
    if srv_replacements:
        srv_html = re.sub(r'|'.join(map(re.escape, srv_replacements)), lambda m: srv_replacements[m.group()], html)
    db.set_notes_for(field, item_id, db_html, searchable_text, resources)
    rd.outheaders['Content-Type'] = 'text/html; charset=UTF-8'
    return srv_html


def sanitize_content_disposition(x: str) -> str:
    return re.sub(r'[^a-zA-Z0-9./-]', '-', x)


def data_file(rd: RequestData, fname: str, path: str, stat_result: os.stat_result) -> ETaggedFile:
    cd = sanitize_content_disposition(rd.query.get('content_disposition', 'attachment'))
    # Content-Type for this response is guessed from the filename when the
    # response is sent, see http_response.py
    add_sandbox_headers(rd, guess_type(fname)[0] or '')
    rd.outheaders['Content-Disposition'] = (
        f'''{cd}; filename="{fname_for_content_disposition(fname)}"; filename*=utf-8''{fname_for_content_disposition(fname, as_encoded_unicode=True)}'''
    )
    return rd.filesystem_file_with_custom_etag(share_open(path, 'rb'), stat_result.st_dev, stat_result.st_ino, stat_result.st_size, stat_result.st_mtime)


def get_db_for_data_file(ctx: Context, rd: RequestData, book_id: int, library_id: str | None) -> Cache:
    db = get_db(ctx, rd, library_id)
    if db is None:
        raise HTTPNotFound(f'Library {library_id} not found')
    if not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    return db


@endpoint('/data-files/get/{book_id}/{relpath}/{library_id=None}', types={'book_id': int})
def get_data_file(ctx: Context, rd: RequestData, book_id: int, relpath: str, library_id: str | None) -> ETaggedFile:
    db = get_db_for_data_file(ctx, rd, book_id, library_id)
    for ef in db.list_extra_files(book_id, pattern=DATA_FILE_PATTERN):
        if ef.relpath == relpath:
            return data_file(rd, relpath.rpartition('/')[2], ef.file_path, ef.stat_result)
    raise HTTPNotFound(f'No data file {relpath} in book {book_id} in library {library_id}')


def strerr(e: Exception) -> str:
    # Don't leak the filepath in the error response
    if isinstance(e, OSError):
        return e.strerror or str(e)
    return str(e)


@endpoint(
    '/data-files/upload/{book_id}/{library_id=None}',
    needs_db_write=True,
    methods={'POST'},
    types={'book_id': int},
    postprocess=json,
)
def upload_data_files(ctx: Context, rd: RequestData, book_id: int, library_id: str | None) -> dict[str, object]:
    db = get_db_for_data_file(ctx, rd, book_id, library_id)
    files: dict[str, ReadOnlyFileBuffer] = {}
    try:
        recvd = load_json_file(rd.request_body_file)
        for x in recvd:
            data = from_base64_bytes(x['data_url'].split(',', 1)[-1])
            relpath = f'{DATA_DIR_NAME}/{x["name"]}'
            files[relpath] = ReadOnlyFileBuffer(data, x['name'])
    except Exception as err:
        raise HTTPBadRequest(f'Invalid query: {err}')
    err = ''
    try:
        db.add_extra_files(book_id, files)  # ty: ignore[invalid-argument-type]
    except Exception as e:
        err = strerr(e)
    data_files = db.list_extra_files(book_id, use_cache=False, pattern=DATA_FILE_PATTERN)
    return {'error': err, 'data_files': {e.relpath: encode_stat_result(e.stat_result) for e in data_files}}


@endpoint(
    '/data-files/remove/{book_id}/{library_id=None}',
    needs_db_write=True,
    methods={'POST'},
    types={'book_id': int},
    postprocess=json,
)
def remove_data_files(ctx: Context, rd: RequestData, book_id: int, library_id: str | None) -> dict[str, object]:
    db = get_db_for_data_file(ctx, rd, book_id, library_id)
    try:
        relpaths = load_json_file(rd.request_body_file)
        if not isinstance(relpaths, list):
            raise TypeError('files to remove must be a list')
        # The other files in the book folder cannot be removed with this
        if not all(isinstance(x, str) and x.startswith(DATA_DIR_NAME + '/') for x in relpaths):
            raise ValueError('only data files can be removed')
    except Exception as err:
        raise HTTPBadRequest(f'Invalid query: {err}')

    errors = db.remove_extra_files(book_id, relpaths, permanent=True)
    data_files = db.list_extra_files(book_id, use_cache=False, pattern=DATA_FILE_PATTERN)
    ans: dict[str, object] = {'data_files': {e.relpath: encode_stat_result(e.stat_result) for e in data_files}}
    if errors:
        ans['errors'] = {k: strerr(v) for k, v in errors.items() if v is not None}
    return ans
