#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, softwaregames1

# A server for the KOReader progress sync protocol, so that KOReader devices
# can sync reading positions via the calibre Content server. Users log in with
# the username and password of a Content server user. KOReader sends the MD5
# hash of the password as the key. The protocol is defined by the reference
# server at https://github.com/koreader/koreader-sync-server

import hmac
import json
import math
import re
import time
from hashlib import md5
from typing import IO, TYPE_CHECKING

import apsw

from calibre.srv.errors import HTTPForbidden
from calibre.srv.routes import endpoint
from calibre.srv.routes import json as json_postprocess

if TYPE_CHECKING:
    from calibre.db.cache import Cache
    from calibre.srv.auth import AuthController
    from calibre.srv.handler import Context
    from calibre.srv.http_response import RequestData

    type ErrorSpec = tuple[int, int, str]
    type JSONResponse = dict[str, object]

# The error codes and messages used by the reference server, KOReader displays
# the message to the user
UNAUTHORIZED = 401, 2001, 'Unauthorized'
TOO_MANY_ATTEMPTS = 403, 2001, 'Too many login attempts, try again later'
INVALID_REQUEST = 403, 2003, 'Invalid request'
DOCUMENT_MISSING = 403, 2004, "Field 'document' not provided."
REGISTRATION_DISABLED = 402, 2005, 'User registration is disabled. Log in with the username and password of a calibre Content server user.'
DOCUMENT_NOT_SERVABLE = 403, 2007, "Field 'document' contains characters the read route cannot serve."

document_pat = re.compile(r'[A-Za-z0-9_]+')
# Limit the size of the strings stored per document, KOReader sends MD5
# hashes and short XPointers
MAX_FIELD_LENGTH = 4096


def partial_md5(stream: IO[bytes]) -> str:
    """KOReader's util.partialMD5: sample up to twelve 1 KiB blocks, preserving the file position."""
    position = stream.tell()
    digest = md5()
    try:
        for i in range(-1, 11):
            stream.seek(0 if i == -1 else 1024 << (2 * i))
            sample = stream.read(1024)
            if not sample:
                break
            digest.update(sample)
    finally:
        stream.seek(position)
    return digest.hexdigest()


def register_download(ctx: Context, db: Cache, book_id: int, fmt: str, output: IO[bytes], source_document: str | None) -> None:
    """
    Remember the checksum of a downloaded book file, and of the library file it was created from,
    so that KOReader positions synced via either are shared. The book is identified by its UUID,
    which survives metadata edits and distinguishes books in different libraries, and its format,
    since positions cannot be used across formats.
    """
    try:
        document = partial_md5(output)
        book = f'calibre:{db.library_id}:{db.field_for("uuid", book_id)}:{fmt.upper()}'
        ctx.user_manager.register_kosync_documents(book, document, *((source_document,) if source_document else ()))
    except (OSError, apsw.Error) as err:
        log_warning(ctx, f'Failed to register KOReader checksums for book {book_id}: {err}')


def error(rd: RequestData, err: ErrorSpec) -> JSONResponse:
    rd.status_code, code, message = err
    return {'code': code, 'message': message}


def ban_key(ac: AuthController, rd: RequestData) -> str:
    # Failed logins via these endpoints are banned separately from other
    # logins, so that a device retrying with a stale password in the background
    # does not lock out everyone sharing its IP address, such as all users of a
    # reverse proxy
    return f'kosync:{ac.ban_key(rd)}'


def log_warning(ctx: Context, msg: str) -> None:
    if ctx.log is not None:
        ctx.log.warn(msg)


def authorized_user(ctx: Context, rd: RequestData, record_failure: bool = True) -> str | None:
    username = rd.inheaders.get('X-Auth-User', '')
    key = rd.inheaders.get('X-Auth-Key', '')
    # Header values that are not valid UTF-8 are bytes
    if not isinstance(username, str) or not isinstance(key, str) or not username or not key or ':' in username:
        return None
    if not ctx.opts.auth:
        # Authentication is disabled, so the server is open to everyone anyway
        return username
    pw = ctx.user_manager.get(username)
    # Always hash and compare, so that the response time does not reveal
    # whether the user exists
    expected = md5((pw or '').encode('utf-8')).hexdigest().encode('ascii')
    if hmac.compare_digest(expected, key.lower().encode('utf-8')) and pw is not None:
        return username
    if not record_failure:
        return None
    log_warning(ctx, f'Failed KOReader sync login attempt from: {rd.remote_addr}')
    # Count failures towards bans, so that passwords cannot be guessed via
    # these endpoints
    if ctx.auth_controller is not None:
        ctx.auth_controller.ban_list.failed(ban_key(ctx.auth_controller, rd))
    return None


def is_banned(ctx: Context, rd: RequestData) -> bool:
    # Check both the global ban key and the kosync-specific ban key so a client banned
    # from other connections is also banned from kosync automatically.
    ac = ctx.auth_controller
    return ac is not None and (ac.ban_list.is_banned(ac.ban_key(rd)) or ac.ban_list.is_banned(ban_key(ac, rd)))


def accepts_progress(ctx: Context, rd: RequestData) -> bool:
    return rd.method == 'PUT' and not is_banned(ctx, rd) and authorized_user(ctx, rd, record_failure=False) is not None


def check_user(ctx: Context, rd: RequestData) -> tuple[str, None] | tuple[None, JSONResponse]:
    # Return the authorized username or an error response
    if is_banned(ctx, rd):
        log_warning(ctx, f'Too many KOReader sync login attempts from: {rd.remote_addr}')
        return None, error(rd, TOO_MANY_ATTEMPTS)
    username = authorized_user(ctx, rd)
    if username is None:
        return None, error(rd, UNAUTHORIZED)
    if ctx.opts.auth:
        # Used by check_for_write_access() and the access log
        rd.username = username
    # Start recording the checksums of downloaded files, see register_download()
    ctx.user_manager.mark_kosync_in_use()
    return username, None


@endpoint('/kosync/healthcheck', auth_required=False, postprocess=json_postprocess, cache_control='no-cache')
def healthcheck(ctx: Context, rd: RequestData) -> JSONResponse:
    return {'state': 'OK'}


@endpoint('/kosync/users/create', auth_required=False, methods=('POST',), postprocess=json_postprocess, cache_control='no-cache')
def create_user(ctx: Context, rd: RequestData) -> JSONResponse:
    # Users are managed by calibre, not via KOReader
    return error(rd, REGISTRATION_DISABLED)


@endpoint('/kosync/users/auth', auth_required=False, postprocess=json_postprocess, cache_control='no-cache')
def auth_user(ctx: Context, rd: RequestData) -> JSONResponse:
    username, err = check_user(ctx, rd)
    return err or {'authorized': 'OK'}


# PUT /kosync/syncs/progress stores progress, GET /kosync/syncs/progress/document
# returns it. They use a single endpoint since routes cannot differ only in a
# trailing variable.
@endpoint(
    '/kosync/syncs/progress/{document=""}',
    auth_required=False,
    methods=('GET', 'HEAD', 'PUT'),
    accepts_body=accepts_progress,
    postprocess=json_postprocess,
    cache_control='no-cache',
)
def progress(ctx: Context, rd: RequestData, document: str) -> JSONResponse:
    username, err = check_user(ctx, rd)
    if err is not None:
        return err
    assert username is not None  # check_user() returns an error when there is no username
    if rd.method == 'PUT':
        return update_progress(ctx, rd, username)
    return get_progress(ctx, rd, username, document)


def valid_string(x: object) -> bool:
    return isinstance(x, str) and 0 < len(x) <= MAX_FIELD_LENGTH


def update_progress(ctx: Context, rd: RequestData, username: str) -> JSONResponse:
    try:
        # Anonymous users may only make changes from trusted IP addresses and
        # readonly users not at all, as for the rest of the server
        ctx.check_for_write_access(rd)
    except HTTPForbidden as e:
        rd.status_code = e.http_code
        return {'code': 2001, 'message': str(e)}
    try:
        data = json.load(rd.request_body_file)
    except ValueError:
        return error(rd, INVALID_REQUEST)
    if not isinstance(data, dict):
        return error(rd, INVALID_REQUEST)
    document = data.get('document')
    if not isinstance(document, str) or not document or ':' in document:
        return error(rd, DOCUMENT_MISSING)
    if document_pat.fullmatch(document) is None:
        return error(rd, DOCUMENT_NOT_SERVABLE)
    if len(document) > MAX_FIELD_LENGTH:
        return error(rd, INVALID_REQUEST)
    progress, device, device_id = data.get('progress'), data.get('device'), data.get('device_id')
    # KOReader sends page numbers as numbers for PDFs and XPointers as strings
    if isinstance(progress, (int, float)) and not isinstance(progress, bool):
        progress = str(progress)
    try:
        percentage = float(data.get('percentage'))
    except TypeError, ValueError, OverflowError:
        percentage = math.nan
    # KOReader sends the fraction of the document read
    if not 0 <= percentage <= 1 or not valid_string(progress) or not valid_string(device):
        return error(rd, INVALID_REQUEST)
    if device_id is not None and not valid_string(device_id):
        return error(rd, INVALID_REQUEST)
    timestamp = int(time.time())
    if not ctx.user_manager.set_kosync_progress(username, document, progress, percentage, device, device_id, timestamp, anonymous=not ctx.opts.auth):
        # The user was removed after authenticating
        return error(rd, UNAUTHORIZED)
    return {'document': document, 'timestamp': timestamp}


def get_progress(ctx: Context, rd: RequestData, username: str, document: str) -> JSONResponse:
    if not document or ':' in document:
        return error(rd, DOCUMENT_MISSING)
    return ctx.user_manager.kosync_progress(username, document, anonymous=not ctx.opts.auth) or {}
