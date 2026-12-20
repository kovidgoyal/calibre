#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

import errno
import os
import socket
import struct
import sys
from functools import lru_cache
from typing import TYPE_CHECKING

from calibre.constants import filesystem_encoding, get_windows_username, islinux, iswindows

if TYPE_CHECKING:
    from collections.abc import Callable

VADDRESS = None


def eintr_retry_call[**P, R](func: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    while True:
        try:
            return func(*args, **kwargs)
        except OSError as e:
            if getattr(e, 'errno', None) == errno.EINTR:
                continue
            raise


def peer_uid(fd: int) -> int:
    "Return the uid of the process on the other end of the connected unix socket fd. Linux only."
    # socket.socket(fileno=fd) would take ownership of fd, so use a dup
    with socket.fromfd(fd, socket.AF_UNIX, socket.SOCK_STREAM) as s:
        creds = s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
    _pid, uid, _gid = struct.unpack('3i', creds)
    return uid


def is_peer_same_user(fd: int) -> bool:
    """
    Check that the process connected to the unix socket fd belongs to the
    current user. On Linux, abstract unix sockets have no filesystem
    permissions, so any local user can connect to them. On other platforms
    named pipes or filesystem sockets are used, whose access is controlled by
    their creator, so this always returns True.
    """
    if not islinux:
        return True
    if fd < 0:
        return False
    try:
        return peer_uid(fd) == os.getuid()
    except OSError as e:
        print(f'Failed to get credentials of IPC peer, rejecting connection: {e}', file=sys.stderr)
        return False


@lru_cache
def socket_address(which: str) -> str:
    from calibre import force_unicode
    from calibre.utils.filenames import ascii_filename

    if iswindows:
        ans = r'\\.\pipe\Calibre' + which
        try:
            user = get_windows_username()
        except Exception:
            user = None
        if user:
            user = ascii_filename(user).replace(' ', '_')
            if user:
                ans += '-' + user[:100] + 'x'
    else:
        user = force_unicode(os.environ.get('USER') or os.path.basename(os.path.expanduser('~')), filesystem_encoding)
        if islinux:
            sock_name = '{}-calibre-{}.socket'.format(ascii_filename(user).replace(' ', '_'), which)
            ans = '\0' + sock_name
        else:
            ans = f'/tmp/calibre-{os.getuid()}-{which}.sock'
    return ans


def gui_socket_address() -> str:
    return socket_address('GUI' if iswindows else 'gui')


def viewer_socket_address() -> str:
    return socket_address('Viewer' if iswindows else 'viewer')


def cyoa_socket_address() -> str:
    return socket_address('CYOA' if iswindows else 'cyoa')
